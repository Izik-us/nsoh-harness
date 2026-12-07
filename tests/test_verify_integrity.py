from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from nsoh.tools.builtin import run_tests
from nsoh.verify.checks import CoverageVerifier, GraphVerifier, ScopeVerifier, TestVerifier, _breaking


def _context(root: Path, known_failures):
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_mod.py").write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")
    old = "def calculate(value):\n    return value + 1\n"
    new = "def calculate(value):\n    return value + 2\n"
    return SimpleNamespace(
        cfg=SimpleNamespace(test_timeout=30),
        root=root,
        py_changed=["src/mod.py"],
        changes={"src/mod.py": (old, new)},
        index=SimpleNamespace(files=set(), symbols={}),
        graph=SimpleNamespace(tests_for=lambda _touched: ["tests/test_mod.py"]),
        constitution=SimpleNamespace(known_failures=known_failures),
        input_broker=None,
    )


def test_pytest_runner_does_not_stop_at_first_failure(tmp_path, monkeypatch):
    import nsoh.verify.checks as checks

    captured = {}
    def fake_run_shell(command, cwd, timeout, **kwargs):
        captured["command"] = command
        return SimpleNamespace(rc=0, output="1 passed\n")
    monkeypatch.setattr(checks, "run_shell", fake_run_shell)

    verifier = TestVerifier()
    verifier._pytest(SimpleNamespace(root=tmp_path, cfg=SimpleNamespace(test_timeout=30), input_broker=None), ["tests"])
    assert " -x " not in f" {captured['command']} "


def test_exact_known_failure_id_with_parameter_brackets_is_deselected(tmp_path):
    nodeid = "tests/test_mod.py::test_known[param value]"
    ctx = _context(tmp_path, [nodeid])
    verifier = TestVerifier()
    captured = {}

    def fake_pytest(_ctx, args):
        captured["args"] = args
        return 0, "1 passed, 1 deselected in 0.10s"

    verifier._pytest = fake_pytest
    verdict = verifier.run(ctx)

    assert verdict.status == "PASSED"
    assert f"--deselect={nodeid}" in captured["args"]


def test_explicit_glob_known_failure_is_expanded_to_exact_collected_nodeids(tmp_path):
    ctx = _context(tmp_path, [{"pattern": "tests/test_mod.py::test_param[[]*]", "match": "glob"}])
    verifier = TestVerifier()
    calls = []

    def fake_pytest(_ctx, args):
        calls.append(args)
        if "--collect-only" in args:
            return 0, (
                "tests/test_mod.py::test_param[one]\n"
                "tests/test_mod.py::test_param[two]\n"
                "tests/test_mod.py::test_other\n"
                "3 tests collected\n"
            )
        return 0, "1 passed, 2 deselected in 0.10s"

    verifier._pytest = fake_pytest
    verdict = verifier.run(ctx)

    assert verdict.status == "PASSED"
    assert "--deselect=tests/test_mod.py::test_param[one]" in calls[-1]
    assert "--deselect=tests/test_mod.py::test_param[two]" in calls[-1]
    assert not any("test_other" in arg for arg in calls[-1])


def test_new_failure_is_not_hidden_by_a_known_failure(tmp_path):
    ctx = _context(tmp_path, ["tests/test_mod.py::test_known[param]"])
    verifier = TestVerifier()
    captured = {}

    def fake_pytest(_ctx, args):
        captured["args"] = args
        return 1, (
            "FAILED tests/test_mod.py::test_new - AssertionError: regression\n"
            "1 passed, 1 failed, 1 deselected in 0.10s\n"
        )

    verifier._pytest = fake_pytest
    verdict = verifier.run(ctx)
    assert verdict.status == "FAILED"
    assert "test_new" in verdict.summary
    assert "--deselect=tests/test_mod.py::test_known[param]" in captured["args"]


def test_only_known_failures_without_any_other_passed_test_are_not_accepted(tmp_path):
    known = "tests/test_mod.py::test_known"
    ctx = _context(tmp_path, [known])
    verifier = TestVerifier()

    def fake_pytest(_ctx, args):
        return 1, f"FAILED {known} - AssertionError\n1 failed\n"

    verifier._pytest = fake_pytest
    verdict = verifier.run(ctx)
    assert verdict.status == "FAILED"


def test_known_failure_matching_is_exact_even_with_parameter_brackets(tmp_path):
    known = "tests/test_mod.py::test_known[param]"
    ctx = _context(tmp_path, [known])
    verifier = TestVerifier()

    def fake_pytest(_ctx, args):
        return 1, (
            f"FAILED {known} - AssertionError\n"
            "1 passed, 1 failed in 0.10s\n"
        )

    verifier._pytest = fake_pytest
    verdict = verifier.run(ctx)
    assert verdict.status == "PASSED"


def test_test_verifier_rejects_success_exit_when_every_test_was_skipped(tmp_path):
    ctx = _context(tmp_path, [])
    verifier = TestVerifier()
    verifier._pytest = lambda _ctx, _args: (0, "3 skipped in 0.10s")
    verdict = verifier.run(ctx)
    assert verdict.status == "SKIPPED"
    assert not verdict.ok
    assert "no test passed" in verdict.summary.lower()


def test_run_tests_tool_does_not_report_all_skipped_as_success(tmp_path, monkeypatch):
    import nsoh.tools.builtin as builtin

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_mod.py").write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")

    class Permissions:
        def authorize(self, *_args, **_kwargs):
            return True, "approved"

    ctx = SimpleNamespace(
        ws=SimpleNamespace(sb=SimpleNamespace(path=tmp_path)),
        cfg=SimpleNamespace(test_timeout=30),
        perms=Permissions(),
    )
    monkeypatch.setattr(builtin, "_input_broker", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        builtin, "run_shell",
        lambda *_args, **_kwargs: SimpleNamespace(rc=0, output="2 skipped in 0.10s"),
    )
    result = run_tests({"paths": ["tests/test_mod.py"]}, ctx)
    assert not result.ok
    assert "SKIPPED" in result.output


def test_scope_verifier_rejects_deleted_and_emptied_python_public_symbols(tmp_path):
    old = "def public_api(value):\n    return value + 1\n"
    for new in (None, ""):
        ctx = SimpleNamespace(
            changes={"pkg/api.py": (old, new)},
            allowed_files={"pkg/api.py"},
            constitution=SimpleNamespace(protected_paths=[]),
            cfg=SimpleNamespace(max_changed_lines=500),
            allow_removals=False,
        )
        verdict = ScopeVerifier().run(ctx)
        assert not verdict.ok
        assert "removed public symbol" in verdict.summary


def test_deleted_module_importers_are_included_in_test_selection(tmp_path):
    test_file = tmp_path / "tests" / "test_consumer.py"
    test_file.parent.mkdir()
    test_file.write_text("def test_consumer():\\n    assert True\\n", encoding="utf-8")
    module_id = "pkg/api.py::<module>"
    module = SimpleNamespace(file="pkg/api.py", kind="module", is_test=False)
    index = SimpleNamespace(files={"tests/test_consumer.py"}, symbols={module_id: module})
    observed = {}

    class Graph:
        def tests_for(self, touched):
            observed["touched"] = list(touched)
            return ["tests/test_consumer.py"] if module_id in touched else []

    ctx = SimpleNamespace(
        index=index,
        graph=Graph(),
        py_changed=["pkg/api.py"],
        changes={"pkg/api.py": ("def public_api():\\n    return 1\\n", None)},
        root=tmp_path,
        constitution=SimpleNamespace(known_failures=[]),
        cfg=SimpleNamespace(test_timeout=30),
        input_broker=None,
    )
    verifier = TestVerifier()
    verifier._pytest = lambda _ctx, args: (0, "1 passed in 0.01s")
    verdict = verifier.run(ctx)

    assert verdict.ok
    assert module_id in observed["touched"]


def test_unexamined_non_python_change_produces_blocking_not_run(tmp_path):
    ctx = SimpleNamespace(
        changes={"assets/payload.bin": (None, "new opaque payload")},
        py_changed=[],
        root=tmp_path,
        cache={},
    )
    verdict = CoverageVerifier().run(ctx)
    assert not verdict.ok
    assert verdict.blocking
    assert verdict.status == "NOT RUN"
    assert "assets/payload.bin" in verdict.summary


def test_scope_verifier_explicitly_rejects_compiled_bytecode(tmp_path):
    ctx = SimpleNamespace(
        changes={"pkg/__pycache__/api.cpython-312.pyc": (None, None)},
        allowed_files={"pkg/__pycache__/api.cpython-312.pyc"},
        constitution=SimpleNamespace(protected_paths=[]),
        cfg=SimpleNamespace(max_changed_lines=500),
        allow_removals=False,
    )
    verdict = ScopeVerifier().run(ctx)
    assert not verdict.ok
    assert "bytecode" in verdict.summary.lower()


@pytest.mark.parametrize(("old", "new"), [
    ([{"name": "a", "kind": "pos", "default": False},
      {"name": "b", "kind": "pos", "default": True}],
     [{"name": "a", "kind": "pos", "default": False},
      {"name": "rest", "kind": "vararg", "default": True}]),
    ([{"name": "a", "kind": "pos", "default": False}],
     [{"name": "a", "kind": "pos", "default": False},
      {"name": "required", "kind": "kwonly", "default": False}]),
    ([{"name": "a", "kind": "pos", "default": False},
      {"name": "rest", "kind": "vararg", "default": True}],
     [{"name": "a", "kind": "pos", "default": False}]),
    ([{"name": "a", "kind": "pos", "default": False},
      {"name": "b", "kind": "pos", "default": False}],
     [{"name": "inserted", "kind": "pos", "default": True},
      {"name": "a", "kind": "pos", "default": False},
      {"name": "b", "kind": "pos", "default": False}]),
    ([{"name": "a", "kind": "pos", "default": True}],
     [{"name": "a", "kind": "pos", "default": False}]),
])
def test_signature_guard_detects_previously_valid_call_shapes_that_no_longer_bind(old, new):
    assert _breaking(old, new)


def test_graph_verifier_checks_constructor_changes_and_same_file_callers(tmp_path):
    old = (
        "class API:\\n"
        "    def __init__(self, value, mode='safe'):\\n"
        "        self.value = value\\n"
        "\\n"
        "def build():\\n"
        "    return API(1)\\n"
    )
    new = (
        "class API:\\n"
        "    def __init__(self, value, mode):\\n"
        "        self.value = value\\n"
        "\\n"
        "def build():\\n"
        "    return API(1)\\n"
    )
    caller_id = "pkg/api.py::build"
    class Graph:
        def callers(self, _sid):
            return {caller_id}

    index = SimpleNamespace(symbols={
        caller_id: SimpleNamespace(file="pkg/api.py", kind="function")
    })
    ctx = SimpleNamespace(
        py_changed=["pkg/api.py"],
        changes={"pkg/api.py": (old, new)},
        index=index,
        graph=Graph(),
        root=tmp_path,
    )
    verdict = GraphVerifier().run(ctx)
    assert not verdict.ok
    assert "constructor" in verdict.summary.lower() or "api" in verdict.summary.lower()


def test_graph_verifier_accepts_changed_callers_when_the_new_call_shape_is_valid(tmp_path):
    old = (
        "class API:\\n"
        "    def __init__(self, value, mode='safe'):\\n"
        "        self.value = value\\n"
        "\\n"
        "def build():\\n"
        "    return API(1)\\n"
    )
    new = (
        "class API:\\n"
        "    def __init__(self, value, mode):\\n"
        "        self.value = value\\n"
        "\\n"
        "def build():\\n"
        "    return API(1, 'fast')\\n"
    )
    caller_id = "pkg/api.py::build"
    class Graph:
        def callers(self, _sid):
            return {caller_id}

    index = SimpleNamespace(symbols={
        caller_id: SimpleNamespace(file="pkg/api.py", kind="function")
    })
    ctx = SimpleNamespace(
        py_changed=["pkg/api.py"],
        changes={"pkg/api.py": (old, new)},
        index=index,
        graph=Graph(),
        root=tmp_path,
    )
    verdict = GraphVerifier().run(ctx)
    assert verdict.ok


def test_scope_verifier_rejects_removed_public_method(tmp_path):
    old = "class API:\\n    def public_method(self, value):\\n        return value\\n"
    new = "class API:\\n    pass\\n"
    ctx = SimpleNamespace(
        changes={"pkg/api.py": (old, new)},
        allowed_files={"pkg/api.py"},
        constitution=SimpleNamespace(protected_paths=[]),
        cfg=SimpleNamespace(max_changed_lines=500),
        allow_removals=False,
    )
    verdict = ScopeVerifier().run(ctx)
    assert not verdict.ok
    assert "public_method" in verdict.summary
