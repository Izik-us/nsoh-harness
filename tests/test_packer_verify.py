
from nsoh.index.graph import CodeGraph
from nsoh.index.spec import SpecReport, check_snippet
from nsoh.index.store import Index
from nsoh.memory.constitution import Constitution
from nsoh.patching.edits import Edit, apply_edits
from nsoh.patching.sandbox import Sandbox
from nsoh.retrieval.hybrid import Searcher
from nsoh.retrieval.packer import Packer
from nsoh.utilities.config import HarnessConfig
from nsoh.verify import checks
from nsoh.verify.base import Pipeline, VerifyContext, all_blocking_ok
from nsoh.verify.checks import LintVerifier, TestVerifier, default_verifiers


def env(toy, **cfg):
    c = HarnessConfig.load(toy, **cfg)
    sb = Sandbox(toy, c.state_dir, "t").create()
    idx = Index(sb.path, c.state_dir / "i.db")
    idx.update()
    return c, sb, idx, CodeGraph(idx)


def verdicts(c, sb, idx, g, edits, allowed=("pkg/core.py",)):
    sb.reset()
    apply_edits(sb.path, edits)
    ctx = VerifyContext(c, sb, idx, g, Constitution(), sb.changes(), set(allowed))
    return {v.name: v for v in Pipeline(default_verifiers()).run(ctx, fail_fast=False)}


def test_packer_budget_homonym_and_overflow(toy):
    c, sb, idx, g = env(toy, pack_budget=900)
    pack = Packer(g, c, Constitution(invariants=["keep it small"])).build("fix add", ["pkg/core.py::add"])
    assert pack.tokens <= 900 * 1.15 and "TARGET pkg/core.py" in pack.text and "keep it small" in pack.text
    assert "also defined in: pkg/old.py" in pack.text          # homonym disambiguation
    big = Packer(g, HarnessConfig.load(toy, pack_budget=300), Constitution()).build("x", ["pkg/core.py::Calculator"])
    assert big.overflow is False or "SKELETON" in big.text


def test_verifiers_catch_each_failure_class(toy):
    c, sb, idx, g = env(toy)
    v = verdicts(c, sb, idx, g, [Edit("pkg/core.py", "return a - b", "return a +")])
    assert not v["syntax"].ok
    v = verdicts(c, sb, idx, g, [Edit("pkg/util.py", "return add(x, x)", "return x + x")])
    assert not v["scope"].ok                                           # outside allowed files
    v = verdicts(c, sb, idx, g, [Edit("pkg/core.py", "def add(a, b):", "def add(a, b, c):")])
    assert not v["graph"].ok and "callers not updated" in v["graph"].summary
    v = verdicts(c, sb, idx, g, [Edit("pkg/core.py", "return a - b", "return a * b")])
    assert v["syntax"].ok and not v["tests"].ok and "test_add" in v["tests"].summary
    v = verdicts(c, sb, idx, g, [Edit("pkg/core.py", "return a - b", "return a + b")])
    assert all(x.status == "PASSED" or (x.skipped and not x.blocking) for x in v.values())
    assert not v["tests"].skipped



def test_adapter_diagnostics_are_part_of_acceptance_gate(toy, monkeypatch):
    class FakeAdapter:
        language = "javascript"

        def capabilities(self):
            return {"diagnostics": True}

        def diagnostics(self, path, source):
            from nsoh.adapters.base import AdapterResult
            return AdapterResult(False, diagnostics=["unexpected token"])

    c, sb, idx, g = env(toy)
    monkeypatch.setattr(checks, "detect_adapter", lambda filename: FakeAdapter())
    ctx = VerifyContext(
        c, sb, idx, g, Constitution(),
        {"pkg/bad.js": (None, "const = ;")}, {"pkg/bad.js"},
    )
    verdict = checks.AdapterDiagnosticsVerifier().run(ctx)
    assert not verdict.ok and verdict.blocking and "unexpected token" in verdict.summary
    assert "adapter-diagnostics" in [verifier.name for verifier in default_verifiers()]
    idx.close()
    sb.cleanup()


def test_adapter_diagnostics_unavailable_is_explicitly_not_run(toy, monkeypatch):
    class FakeAdapter:
        language = "matlab"

        def capabilities(self):
            return {"diagnostics": False}

    c, sb, idx, g = env(toy)
    monkeypatch.setattr(checks, "detect_adapter", lambda filename: FakeAdapter())
    ctx = VerifyContext(
        c, sb, idx, g, Constitution(),
        {"pkg/file.m": (None, "disp(1)")}, {"pkg/file.m"},
    )
    verdict = checks.AdapterDiagnosticsVerifier().run(ctx)
    assert verdict.status == "NOT RUN" and verdict.skipped and not verdict.blocking
    idx.close()
    sb.cleanup()


def test_lint_verifier_fails_closed_when_ruff_output_is_unreadable(toy, monkeypatch):
    c, sb, idx, g = env(toy)
    monkeypatch.setattr(checks.shutil, "which", lambda _: "ruff")
    monkeypatch.setattr(checks, "run", lambda *args, **kwargs: (2, "ruff configuration error"))
    ctx = VerifyContext(c, sb, idx, g, Constitution(), {"pkg/core.py": ("old", "new")}, {"pkg/core.py"})
    verdict = LintVerifier().run(ctx)
    assert not verdict.ok and not verdict.skipped and verdict.status == "ERROR" and "ruff exited" in verdict.summary
    idx.close()
    sb.cleanup()


def test_pytest_exit_five_is_skipped_and_does_not_pass(toy, monkeypatch):
    c, sb, idx, g = env(toy)
    test_file = sb.path / "tests" / "test_empty_collection.py"
    test_file.write_text("# no tests collected\n", encoding="utf-8")
    ctx = VerifyContext(c, sb, idx, g, Constitution(),
                        {"tests/test_empty_collection.py": (None, "# no tests collected\n")}, {"tests/test_empty_collection.py"})
    from nsoh.utilities.shell import ShellResult
    monkeypatch.setattr(checks, "run_shell",
                        lambda *args, **kwargs: ShellResult(5, "no tests collected", 0.0))
    verdict = TestVerifier().run(ctx)
    assert verdict.status == "SKIPPED" and verdict.skipped
    assert not all_blocking_ok([verdict])
    idx.close()
    sb.cleanup()


def test_spec_snippet_drift(toy):
    c, sb, idx, g = env(toy)
    rep = SpecReport()
    check_snippet("from pkg import add, Nope\nadd(a=1, c=2)\n", idx, g, rep, "doc")
    kinds = {f.kind for f in rep.findings}
    assert {"snippet-import", "snippet-kwarg"} <= kinds


def test_search_ranks_by_identifier(toy):
    c, sb, idx, g = env(toy)
    top = Searcher(idx).query("compute the mean of a list", 3)
    assert top[0][0] == "pkg/core.py::Calculator.mean"


def test_test_verifier_uses_shared_input_broker_for_runtime_prompts(toy, monkeypatch):
    from nsoh.core.input_broker import InputBroker
    from nsoh.utilities.shell import ShellResult

    c, sb, idx, g = env(toy)
    test_file = sb.path / "tests" / "test_prompt.py"
    test_file.write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")
    prompts = []
    broker = InputBroker(ask=lambda prompt, options: prompts.append(prompt) or "approved")

    def fake_shell(command, cwd, timeout, env=None, input_handler=None, **kwargs):
        assert input_handler is not None
        assert input_handler("Enter test fixture value: ") == "approved"
        return ShellResult(0, "1 passed", 0.0)

    monkeypatch.setattr(checks, "run_shell", fake_shell)
    ctx = VerifyContext(c, sb, idx, g, Constitution(),
                        {"tests/test_prompt.py": (None, test_file.read_text())},
                        {"tests/test_prompt.py"}, input_broker=broker)
    verdict = TestVerifier().run(ctx)
    assert verdict.ok and prompts == ["Enter test fixture value: "]
    idx.close()
    sb.cleanup()
