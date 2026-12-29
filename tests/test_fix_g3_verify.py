"""Group G3 fixes: verification integrity (fixes.md Part 2 items 2.1-2.8, 2.10 and Part 12 items 1, 8, 9, 13, 14)."""
import argparse
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from conftest import GOOD_EDIT

from nsoh.index.graph import CodeGraph
from nsoh.index.store import Index
from nsoh.llm.client import ScriptedLLM
from nsoh.memory.constitution import Constitution
from nsoh.memory.episodic import edit_hash
from nsoh.memory.ledger import FactLedger
from nsoh.orchestrator import machine
from nsoh.orchestrator.machine import Orchestrator
from nsoh.orchestrator.report import RunReport
from nsoh.orchestrator.router import Action, Signals, decide
from nsoh.orchestrator.state import Phase, Subtask
from nsoh.patching.edits import Edit
from nsoh.patching.sandbox import Sandbox
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.shell import ShellResult
from nsoh.utilities.textio import JSONFileError
from nsoh.verify import checks
from nsoh.verify.base import Pipeline, Verdict, VerifyContext
from nsoh.verify.checks import (
    AdapterDiagnosticsVerifier,
    ContractVerifier,
    GraphVerifier,
    ScopeVerifier,
    TestVerifier,
    _breaking,
    default_verifiers,
)

PY = sys.executable
ST = Subtask("t1", "fix add", "Fix add() so it returns the sum of a and b", symbols=["pkg/core.py::add"])
NOOP_EDIT = {"analysis": "noop", "confidence": 0.99, "edits": [
    {"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a - b"}]}


def run(toy, script, st=ST, **kw):
    cfg = HarnessConfig.load(toy, n_samples=kw.pop("n", 2), **kw)
    return Orchestrator(cfg, ScriptedLLM(script), log=lambda *_: None).run(st.goal, subtasks=[st])


def env(repo, con=None):
    c = HarnessConfig.load(repo)
    sb = Sandbox(repo, c.state_dir, "g3").create()
    idx = Index(sb.path, c.state_dir / "g3.db")
    idx.update()
    return c, sb, idx, CodeGraph(idx), con or Constitution()


def ctx_of(c, sb, idx, g, con, allowed=(), **kw):
    return VerifyContext(c, sb, idx, g, con, sb.changes(), set(allowed), **kw)


def close(sb, idx):
    idx.close()
    sb.reset()
    sb.cleanup()


def p(params):
    """'a, b=, *args, *, k, k2=, **kw' -> index-style params."""
    out, kwonly = [], False
    for tok in [t.strip() for t in params.split(",") if t.strip()]:
        if tok == "*":
            kwonly = True
        elif tok.startswith("**"):
            out.append({"name": tok[2:], "kind": "kwarg", "default": True})
        elif tok.startswith("*"):
            out.append({"name": tok[1:], "kind": "vararg", "default": True})
            kwonly = True
        else:
            out.append({"name": tok.rstrip("="), "kind": "kwonly" if kwonly else "pos", "default": tok.endswith("=")})
    return out


# ----------------------------------------------------------------------------------------------- 2.1 no-op edits
def test_noop_sample_loses_to_real_fix(toy):
    rep = run(toy, [NOOP_EDIT, GOOD_EDIT])
    t = rep.tasks[0]
    assert rep.ok and "return a + b" in rep.patch
    assert t.attempts[0].failure_kind == "noop" and not t.attempts[0].ok


def test_only_noop_samples_fail_the_run(toy):
    rep = run(toy, [NOOP_EDIT], n=1)
    assert not rep.ok and rep.tasks[0].phase == Phase.FAILED
    assert all(a.failure_kind == "noop" for a in rep.tasks[0].attempts)


def test_workspace_rejects_noop_edit(toy):
    from nsoh.core.workspace import Workspace
    ws = Workspace(HarnessConfig.load(toy), ScriptedLLM([]))
    try:
        r = ws.try_edits([Edit("pkg/core.py", "    return a - b", "    return a - b")])
        assert not r["ok"] and r["verdicts"][0].name == "noop" and not ws.commits
    finally:
        ws.close()


# --------------------------------------------------------------------------- 2.2 known failures and stop-on-first
KNOWN_TESTS = textwrap.dedent('''
    import pytest

    def test_a_known():
        assert False

    def test_b_new():
        assert False

    @pytest.mark.parametrize("x", [1, 2])
    def test_p(x):
        assert x == 1
''')


def _test_file_ctx(toy, body, known):
    c, sb, idx, g, con = env(toy, Constitution(known_failures=known))
    (sb.path / "tests" / "test_k.py").write_text(body)
    return c, sb, idx, g, con, ctx_of(c, sb, idx, g, con, allow_test_edits=True)


def test_known_failure_first_does_not_hide_new_failure(toy):
    c, sb, idx, g, con, ctx = _test_file_ctx(toy, KNOWN_TESTS, ["tests/test_k.py::test_a_known", "tests/test_k.py::test_p[2]"])
    v = TestVerifier().run(ctx)
    close(sb, idx)
    assert v.status == "FAILED" and "test_b_new" in v.summary


def test_parametrized_known_failure_matches_itself(toy):
    body = "import pytest\n\n@pytest.mark.parametrize('x', [1, 2])\ndef test_p(x):\n    assert x == 1\n\ndef test_ok():\n    pass\n"
    c, sb, idx, g, con, ctx = _test_file_ctx(toy, body, ["tests/test_k.py::test_p[2]"])
    v = TestVerifier().run(ctx)
    close(sb, idx)
    assert v.status == "PASSED", v.summary


def test_glob_known_failures_need_explicit_marker_and_another_pass(toy):
    body = "def test_net_1():\n    assert False\n"
    c, sb, idx, g, con, ctx = _test_file_ctx(toy, body, ["glob:tests/test_k.py::test_net_*"])
    v = TestVerifier().run(ctx)          # only known failures and nothing else passed: not a pass
    close(sb, idx)
    assert v.status != "PASSED"
    assert checks.known_failure_rules(["a::b[1]", "glob:x::*"]) == (["a::b[1]"], ["x::*"])


def test_test_cap_is_reported(toy, monkeypatch):
    c, sb, idx, g, con = env(toy)
    for i in range(8):
        (sb.path / "tests" / f"test_n{i}.py").write_text("def test_x():\n    pass\n")
    monkeypatch.setattr(TestVerifier, "_pytest", lambda self, ctx, args: (0, "6 passed in 0.01s"))
    v = TestVerifier().run(ctx_of(c, sb, idx, g, con))
    close(sb, idx)
    assert v.ok and "2 more impacted test file(s) not run" in v.summary


# ------------------------------------------------------------------------------------- 2.3 all-skipped test runs
def test_all_skipped_tests_do_not_pass(toy):
    body = "import pytest\n\n@pytest.mark.skip\ndef test_s():\n    pass\n"
    c, sb, idx, g, con, ctx = _test_file_ctx(toy, body, [])
    v = TestVerifier().run(ctx)
    close(sb, idx)
    assert v.status == "SKIPPED" and not v.ok and not v.blocking


def test_run_tests_tool_does_not_count_skipped_as_passed(toy, monkeypatch):
    from nsoh.core.workspace import Workspace
    from nsoh.tools import builtin
    from nsoh.tools.registry import ToolContext
    from nsoh.utilities.permissions import Permissions
    ws = Workspace(HarnessConfig.load(toy), ScriptedLLM([]))
    try:
        monkeypatch.setattr(builtin, "run_shell", lambda *a, **k: ShellResult(0, "s\n1 skipped in 0.01s", 0.0))
        ctx = ToolContext(ws=ws, mem=None, cfg=ws.cfg, perms=Permissions(None, mode="auto"))
        r = builtin.run_tests({"paths": ["tests"]}, ctx)
        assert not r.ok and "SKIPPED" in r.output
        monkeypatch.setattr(builtin, "run_shell", lambda *a, **k: ShellResult(0, "3 passed in 0.01s", 0.0))
        assert builtin.run_tests({"paths": ["tests"]}, ctx).ok
    finally:
        ws.close()


# ------------------------------------------------------------- 2.4 deletions, renames, emptied and unexamined files
def _pipeline(c, sb, idx, g, con, allowed=()):
    ctx = ctx_of(c, sb, idx, g, con, allowed)
    return ctx, {v.name: v for v in Pipeline(default_verifiers()).run(ctx, fail_fast=False)}


def test_deleting_imported_module_is_blocked_and_selects_importer_tests(toy, monkeypatch):
    c, sb, idx, g, con = env(toy)
    (sb.path / "pkg" / "core.py").unlink()
    seen = []
    monkeypatch.setattr(TestVerifier, "_pytest", lambda self, ctx, args: seen.append(args) or (0, "1 passed in 0.01s"))
    ctx, vs = _pipeline(c, sb, idx, g, con)
    close(sb, idx)
    assert "pkg/core.py" in ctx.changes and ctx.changes["pkg/core.py"][1] is None
    assert vs["scope"].failed and "add" in vs["scope"].summary
    assert seen and "tests/test_core.py" in seen[0]


def test_emptying_a_file_is_blocked(toy):
    c, sb, idx, g, con = env(toy)
    (sb.path / "pkg" / "util.py").write_text("")
    _, vs = _pipeline(c, sb, idx, g, con)
    close(sb, idx)
    assert vs["scope"].failed and "double" in vs["scope"].summary


def test_renaming_a_module_shows_the_deleted_side(toy):
    c, sb, idx, g, con = env(toy)
    (sb.path / "pkg" / "util.py").rename(sb.path / "pkg" / "helpers.py")
    ctx, vs = _pipeline(c, sb, idx, g, con)
    close(sb, idx)
    assert set(ctx.changes) == {"pkg/util.py", "pkg/helpers.py"}
    assert vs["scope"].failed and "pkg/util.py" in vs["scope"].summary


def test_unexamined_file_gets_blocking_not_run(toy):
    c, sb, idx, g, con = env(toy)
    (sb.path / "settings.yaml").write_text("a: 1\n")
    (sb.path / "NOTES.md").write_text("docs are allowed unexamined by default\n")
    _, vs = _pipeline(c, sb, idx, g, con)
    close(sb, idx)
    cov = vs["coverage"]
    assert cov.status == "NOT RUN" and cov.blocking and cov.failed
    assert "settings.yaml" in cov.summary and "NOTES.md" not in cov.summary


def test_bytecode_is_listed_and_rejected(toy):
    c, sb, idx, g, con = env(toy)
    (sb.path / "pkg" / "stray.pyc").write_bytes(b"\x00\x01")
    ctx, vs = _pipeline(c, sb, idx, g, con)
    close(sb, idx)
    assert "pkg/stray.pyc" in ctx.changes and "compiled bytecode" in vs["scope"].summary


def _deletion_patch(rel, text):
    lines = text.splitlines()
    return (f"diff --git a/{rel} b/{rel}\ndeleted file mode 100644\n--- a/{rel}\n+++ /dev/null\n"
            f"@@ -1,{len(lines)} +0,0 @@\n" + "".join(f"-{l}\n" for l in lines))


def test_gate_applies_the_same_rules_and_cleans_up(toy, monkeypatch):
    import tempfile

    from nsoh import zenith
    made, names = [], []
    real_mkstemp, real_sandbox = tempfile.mkstemp, zenith.Sandbox
    monkeypatch.setattr(tempfile, "mkstemp", lambda **k: (lambda r: made.append(r[1]) or r)(real_mkstemp(**k)))

    class Spy(real_sandbox):
        def __init__(self, repo, state_dir, name, *a, **k):
            names.append(name)
            super().__init__(repo, state_dir, name, *a, **k)

    monkeypatch.setattr(zenith, "Sandbox", Spy)
    eng = zenith.CodexEngine(toy, llm=ScriptedLLM([]))
    r = eng.gate(_deletion_patch("pkg/util.py", (toy / "pkg" / "util.py").read_text()))
    assert not r["approved"] and "scope" in r["reason"]
    r2 = eng.gate("diff --git a/x.cfg b/x.cfg\nnew file mode 100644\n--- /dev/null\n+++ b/x.cfg\n@@ -0,0 +1 @@\n+a=1\n")
    assert not r2["approved"] and "coverage" in r2["reason"]
    assert made and not any(os.path.exists(m) for m in made)          # 12.8: temporary patch file removed
    assert len(set(names)) == 2 and all(len(n.rsplit("-", 1)[-1]) == 8 for n in names)   # 12.8: random suffix


# ---------------------------------------------------------------------------------- 2.5 signature-break guard
@pytest.mark.parametrize("old,new", [
    ("a, b", "a, *args"),                 # variadic new signature that drops a parameter
    ("a, b=", "a, b"),                    # removed default
    ("a, b", "x=, a=, b="),               # parameter inserted before existing ones
    ("a, *, k=", "a, *, k=, req"),        # new required keyword-only parameter
    ("a, **kw", "a"),                     # **kwargs removed
    ("a, *args", "a, b="),                # *args removed
])
def test_breaking_detects(old, new):
    assert _breaking(p(old), p(new))


@pytest.mark.parametrize("old,new", [
    ("a, b", "a, b, c="),
    ("a, b", "a, b, *args, **kw"),
    ("a, b=", "a, b=, *, k="),
])
def test_breaking_allows_compatible(old, new):
    assert _breaking(p(old), p(new)) is None


SHAPES = {
    "pkg/__init__.py": "",
    "pkg/shapes.py": "class Box:\n    def __init__(self, w):\n        self.w = w\n\n    def area(self):\n        return self.w\n\n    def scale(self, k):\n        return self.w * k\n",
    "pkg/use.py": "from .shapes import Box\n\n\ndef make():\n    return Box(1)\n",
    "pkg/calc.py": "def add(a, b):\n    return a + b\n\n\ndef total(xs):\n    t = 0\n    for x in xs:\n        t = add(t, x)\n    return t\n",
}


@pytest.fixture
def shapes(tmp_path):
    for rel, body in SHAPES.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    (tmp_path / ".nsoh").mkdir()
    return tmp_path


def test_constructor_change_strands_class_callers(shapes):
    c, sb, idx, g, con = env(shapes)
    f = sb.path / "pkg" / "shapes.py"
    f.write_text(f.read_text().replace("def __init__(self, w):", "def __init__(self, w, h):"))
    v = GraphVerifier().run(ctx_of(c, sb, idx, g, con))
    close(sb, idx)
    assert not v.ok and "Box" in v.summary and "pkg/use.py::make" in v.summary


def test_same_file_caller_is_checked_against_new_source(shapes):
    c, sb, idx, g, con = env(shapes)
    f = sb.path / "pkg" / "calc.py"
    f.write_text(f.read_text().replace("def add(a, b):", "def add(a, b, c):"))
    v = GraphVerifier().run(ctx_of(c, sb, idx, g, con))
    assert not v.ok and "pkg/calc.py::total" in v.summary
    f.write_text(f.read_text().replace("t = add(t, x)", "t = add(t, x, 0)"))     # caller updated: fine
    v = GraphVerifier().run(ctx_of(c, sb, idx, g, con))
    close(sb, idx)
    assert v.ok, v.summary


def test_removed_public_method_is_a_scope_failure(shapes):
    c, sb, idx, g, con = env(shapes)
    f = sb.path / "pkg" / "shapes.py"
    f.write_text(f.read_text().split("    def scale")[0].rstrip() + "\n")
    v = ScopeVerifier().run(ctx_of(c, sb, idx, g, con))
    close(sb, idx)
    assert not v.ok and "Box.scale" in v.summary


# ----------------------------------------------------------------------------- 2.6 scope widening / test rewrites
def test_model_cannot_widen_scope_and_rewrite_tests(toy):
    ask = {"analysis": "need the test", "edits": [], "needs": ["tests/test_core.py"]}
    cheat = {"analysis": "fix test", "confidence": 0.9, "edits": [
        {"file": "tests/test_core.py", "search": "    assert add(2, 3) == 5", "replace": "    assert add(2, 3) == -1"}]}
    rep = run(toy, [ask, cheat], n=1, max_repairs=1)
    t = rep.tasks[0]
    assert not rep.ok
    assert "tests/test_core.py" not in t.allowed_files
    assert any(a.failure_kind == "scope" for a in t.attempts)


def test_new_test_file_ok_but_conftest_and_existing_tests_are_not(toy):
    c, sb, idx, g, con = env(toy)
    (sb.path / "tests" / "test_new.py").write_text("def test_n():\n    pass\n")
    assert ScopeVerifier().run(ctx_of(c, sb, idx, g, con, {"pkg/core.py"})).ok
    (sb.path / "tests" / "conftest.py").write_text("import pytest\n")
    v = ScopeVerifier().run(ctx_of(c, sb, idx, g, con, {"pkg/core.py"}))
    assert not v.ok and "conftest.py" in v.summary
    sb.reset()
    f = sb.path / "tests" / "test_core.py"
    f.write_text(f.read_text() + "\n# touched\n")
    v = ScopeVerifier().run(ctx_of(c, sb, idx, g, con))
    assert not v.ok and "modified existing test file" in v.summary
    assert ScopeVerifier().run(ctx_of(c, sb, idx, g, con, allow_test_edits={"tests/test_core.py"})).ok
    close(sb, idx)


def test_report_records_changed_tests():
    r = RunReport("r", "g", ok=True, strength="strong", tests_changed=["tests/test_x.py"])
    assert "tests/test_x.py" in r.to_markdown()


# ------------------------------------------------------------------------------------- 2.7 weak verification
OLD_ST = Subtask("t1", "tidy old add", "Make the legacy add() in pkg/old.py commutative-looking", symbols=["pkg/old.py::add"])
OLD_EDIT = {"analysis": "swap", "confidence": 0.8, "edits": [
    {"file": "pkg/old.py", "search": "    return a + b", "replace": "    return b + a"}]}


def test_weak_acceptance_is_visible(toy):
    rep = run(toy, [OLD_EDIT], st=OLD_ST, n=1)
    assert rep.ok and rep.strength == "weak"
    assert "WEAK VERIFICATION" in rep.to_markdown()
    data = json.loads((toy / ".nsoh" / "runs" / rep.run_id / "report.json").read_text())
    assert data["strength"] == "weak"
    strong = run(toy, [GOOD_EDIT], n=1)
    assert strong.ok and strong.strength == "strong" and "VERIFIED PATCH" in strong.to_markdown()


def test_failed_advisory_contract_does_not_make_attempt_strong():
    vs = [Verdict("tests", False, blocking=False, status="NOT RUN"), Verdict("contracts", False, blocking=False)]
    assert machine._strength(vs) == "weak"
    assert machine._strength([Verdict("tests", True)]) == "strong"


def test_cmd_run_exit_code_for_weak(toy, monkeypatch):
    from nsoh import cli
    monkeypatch.setattr(Orchestrator, "run", lambda self, goal, apply=False: RunReport("r", goal, ok=True, strength="weak"))
    monkeypatch.setattr(cli, "_llm", lambda cfg, tel=None: ScriptedLLM([]))
    a = argparse.Namespace(repo=str(toy), model=None, samples=None, num_ctx=0, budget=None, goal=["x"], apply=False)
    with pytest.raises(SystemExit) as e:
        cli.cmd_run(a)
    assert e.value.code == cli.EXIT_WEAK == 4


def test_submit_and_gate_report_strength(toy):
    from nsoh import zenith
    eng = zenith.CodexEngine(toy, llm=ScriptedLLM([GOOD_EDIT]), n_samples=1)
    assert "strength" in eng.submit(ST.goal)
    import difflib
    old = (toy / "pkg" / "core.py").read_text()
    patch = "".join(difflib.unified_diff(old.splitlines(True), old.replace("return a - b", "return a + b").splitlines(True),
                                         "a/pkg/core.py", "b/pkg/core.py"))
    r = eng.gate(patch)
    assert r["approved"] and r["strength"] == "strong", r


# ------------------------------------------------------------------------------------- 2.8 environment failures
def test_router_escalates_environment_failures():
    assert decide(Signals("tests", status="NOT RUN")) == Action.ESCALATE
    assert decide(Signals("contracts", status="ERROR")) == Action.ESCALATE
    assert decide(Signals("tests", status="FAILED")) == Action.REPAIR


def test_environment_failure_is_not_remembered(toy, monkeypatch):
    real = TestVerifier._pytest
    monkeypatch.setattr(TestVerifier, "_pytest", lambda self, ctx, args: (127, "No module named pytest"))
    rep = run(toy, [GOOD_EDIT], n=1)
    t = rep.tasks[0]
    assert not rep.ok and t.repairs == 0 and any("environment" in h for h in t.history)
    monkeypatch.setattr(TestVerifier, "_pytest", real)
    rep2 = run(toy, [GOOD_EDIT], n=1)
    assert rep2.ok and rep2.tasks[0].attempts and rep2.tasks[0].attempts[0].ok


def test_edit_hash_depends_on_base_content(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    e = [Edit("a.py", "x = 1", "x = 2")]
    h1 = edit_hash(e, tmp_path)
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n")
    assert edit_hash(e, tmp_path) != h1


def test_sampling_seed_includes_run_id(toy):
    seeds = []

    class Spy(ScriptedLLM):
        def chat(self, messages, schema=None, temperature=0.2, seed=None, **kw):
            seeds.append(seed)
            return super().chat(messages, schema, temperature, seed, **kw)

    for _ in range(2):
        cfg = HarnessConfig.load(toy, n_samples=1)
        Orchestrator(cfg, Spy([GOOD_EDIT]), log=lambda *_: None).run(ST.goal, subtasks=[ST])
    assert len(seeds) == 2 and seeds[0] != seeds[1]


# ------------------------------------------------------------------------------------- 2.10 malformed files
def test_malformed_constitution_stops_with_clear_error(toy):
    (toy / ".nsoh" / "constitution.json").write_text('{"protected_paths": ["a/*",],}')
    with pytest.raises(JSONFileError) as e:
        Constitution.load(toy)
    assert "constitution.json" in str(e.value) and "line 1" in str(e.value)


def test_constitution_string_where_list_expected(toy):
    (toy / ".nsoh" / "constitution.json").write_text('{"protected_paths": "secrets/*"}')
    with pytest.raises(JSONFileError, match="protected_paths"):
        Constitution.load(toy)


def test_malformed_config_stops_and_cli_prints_error(toy, capsys):
    (toy / ".nsoh" / "config.json").write_text('{"model": "x",}')
    with pytest.raises(JSONFileError, match="config.json"):
        HarnessConfig.load(toy)
    (toy / ".nsoh" / "config.json").write_text('{"n_samples": "three"}')
    with pytest.raises(JSONFileError, match="n_samples"):
        HarnessConfig.load(toy)
    from nsoh import cli
    with pytest.raises(SystemExit) as e:
        cli.main(["--repo", str(toy), "runs"])
    assert e.value.code == 1 and "n_samples" in capsys.readouterr().err


def test_malformed_ledger_is_not_emptied_and_overwritten(tmp_path):
    f = tmp_path / "facts.json"
    f.write_text('{"n": 1, "facts": [{"id": 1, "bogus": true}]}')
    with pytest.raises(JSONFileError):
        FactLedger(path=f)
    assert "bogus" in f.read_text()


# ------------------------------------------------------------------------------------- Part 12 small fixes
def test_adapter_diagnostics_detail_uses_real_newlines(toy, monkeypatch):
    class Res:
        unsupported, ok, diagnostics, output = False, False, ["bad"], ""

    class Ad:
        language = "x"

        def capabilities(self):
            return {"diagnostics": True}

        def diagnostics(self, path, src):
            return Res()

    monkeypatch.setattr(checks, "detect_adapter", lambda f: Ad())
    c, sb, idx, g, con = env(toy)
    (sb.path / "a.x").write_text("1")
    (sb.path / "b.x").write_text("2")
    v = AdapterDiagnosticsVerifier().run(ctx_of(c, sb, idx, g, con))
    close(sb, idx)
    assert "\n" in v.detail and "\\n" not in v.detail


def test_contract_command_list_is_not_mutated(toy):
    con = Constitution(contracts=[{"name": "c", "cmd": ["python", "-c", "pass"]}])
    c, sb, idx, g, _ = env(toy)
    (sb.path / "pkg" / "util.py").write_text((sb.path / "pkg" / "util.py").read_text() + "\n")
    v = ContractVerifier().run(ctx_of(c, sb, idx, g, con))
    close(sb, idx)
    assert v.ok and con.contracts[0]["cmd"][0] == "python"


def test_removal_allowance_needs_whole_word():
    assert not machine._REMOVAL_RE.search("Use str.removeprefix in parse()")
    assert not machine._REMOVAL_RE.search("handle undeleted rows")
    assert machine._REMOVAL_RE.search("Remove the legacy helper")
    assert machine._REMOVAL_RE.search("delete old_api")


def test_param_accounting_contract_fails_when_method_missing(tmp_path):
    (tmp_path / "torch.py").write_text("def isfinite(p):\n    class _A:\n        def all(self):\n            return True\n    return _A()\n")
    (tmp_path / "chimera.py").write_text(textwrap.dedent('''
        class _P:
            requires_grad = True
            def numel(self):
                return 1

        class CHIMERAv2:
            def __init__(self, **kw):
                pass
            def parameters(self):
                return [_P()]
            def named_parameters(self):
                return [("w", _P())]
            def freeze_pretrained(self):
                pass
    '''))
    script = Path(machine.__file__).resolve().parents[1] / "profiles" / "chimera" / "contracts" / "param_accounting.py"
    root = str(Path(machine.__file__).resolve().parents[2])
    r = subprocess.run([PY, str(script)], capture_output=True, text=True, cwd=tmp_path,
                       env={**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), root])})
    assert r.returncode == 1 and "count_frozen" in r.stdout
