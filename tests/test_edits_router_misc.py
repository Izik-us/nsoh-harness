from pathlib import Path

import pytest
import types

from nsoh.llm.client import extract_json, validate
from nsoh.orchestrator.router import Action, Signals, decide
from nsoh.patching import edits as edit_module
from nsoh.patching.edits import Edit, EditError, apply_edits, diff_symbols
from nsoh.schemas import EDIT_SCHEMA
from nsoh.verify.checks import ScopeVerifier
from nsoh.verify.traceback import compress_output, error_sig


def test_edit_exact_and_atomic(toy):
    apply_edits(toy, [Edit("pkg/core.py", "return a - b", "return a + b")])
    assert "a + b" in (toy / "pkg/core.py").read_text()
    before = (toy / "pkg/util.py").read_text()
    with pytest.raises(EditError):
        apply_edits(toy, [Edit("pkg/util.py", "return add(x, x)", "return 2 * x"), Edit("pkg/util.py", "NOPE NOPE", "x")])
    assert (toy / "pkg/util.py").read_text() == before        # nothing written


def test_edit_fuzzy_indent_and_hints(toy):
    # model flattened the indentation of its search block: fuzzy match re-indents the replacement
    apply_edits(toy, [Edit("pkg/core.py", "for x in xs:\nt = add(t, x)", "for x in xs:\n    t = add(t, x)\n    t += 0")])
    assert "            t += 0" in (toy / "pkg/core.py").read_text()
    with pytest.raises(EditError, match="closest text"):
        apply_edits(toy, [Edit("pkg/core.py", "return self.total(xs) // len(xs)", "x")])
    with pytest.raises(EditError, match="matches \\d+ places"):
        apply_edits(toy, [Edit("pkg/core.py", "return", "return")])
    with pytest.raises(EditError, match="escapes"):
        apply_edits(toy, [Edit("../x.py", "", "x")])
    apply_edits(toy, [Edit("pkg/new.py", "", "X = 1\n")])
    assert (toy / "pkg/new.py").read_text() == "X = 1\n"


def test_empty_search_is_safe_only_for_new_or_expected_empty_files(toy):
    p = toy / "pkg" / "empty.txt"
    p.write_bytes(b"")
    with pytest.raises(EditError, match="expected-content"):
        apply_edits(toy, [Edit("pkg/empty.txt", "", "replacement")])
    apply_edits(toy, [Edit("pkg/empty.txt", "", "replacement", expected="")])
    assert p.read_text(encoding="utf-8") == "replacement"
    with pytest.raises(EditError, match="changed since"):
        apply_edits(toy, [Edit("pkg/empty.txt", "", "other", expected="")])


def test_multi_file_edit_rolls_back_after_write_failure(toy, monkeypatch):
    first, second = toy / "pkg" / "one.txt", toy / "pkg" / "two.txt"
    first.write_text("before one", encoding="utf-8")
    second.write_text("before two", encoding="utf-8")
    original_write = edit_module.write_file

    def fail_second(path, tf, text=None):
        if Path(path) == second:
            raise OSError("simulated write failure")
        return original_write(path, tf, text)

    monkeypatch.setattr(edit_module, "write_file", fail_second)
    with pytest.raises(EditError, match="write failed"):
        apply_edits(toy, [Edit("pkg/one.txt", "before one", "after one"),
                           Edit("pkg/two.txt", "before two", "after two")])
    assert first.read_text(encoding="utf-8") == "before one"
    assert second.read_text(encoding="utf-8") == "before two"


def test_diff_symbols():
    d = diff_symbols("a.py", "def f():\n    return 1\n\ndef g():\n    pass\n", "def f():\n    return 2\n\ndef h():\n    pass\n")
    assert d == {"added": ["h"], "removed": ["g"], "modified": ["f"]}


@pytest.mark.parametrize("sig,expected", [
    (Signals("syntax"), Action.REPAIR),
    (Signals("noop"), Action.RETRY),
    (Signals("noop", retries=3), Action.WIDEN),
    (Signals("noop", retries=3, widen=2), Action.ESCALATE),
    (Signals("noop", needs_resolved=True), Action.WIDEN),
    (Signals("tests", repairs=1, same_error_twice=True), Action.WIDEN),
    (Signals("tests", repairs=0, same_error_twice=True), Action.REPAIR),
    (Signals("tests", repairs=3), Action.DECOMPOSE),
    (Signals("tests", repairs=3, decomposed=True), Action.ESCALATE),
    (Signals("lint", overflow=True), Action.DECOMPOSE),
])
def test_router_table(sig, expected):
    assert decide(sig) == expected


def test_json_and_validation():
    assert extract_json('noise ```json\n{"a": 1}\n``` tail') == {"a": 1}
    assert validate({"edits": [{"file": "x"}]}, EDIT_SCHEMA)       # missing search/replace
    assert not validate({"edits": []}, EDIT_SCHEMA)


def test_traceback_compression():
    raw = "noise\n" * 500 + 'Traceback (most recent call last):\n  File "pkg/core.py", line 3, in add\nValueError: bad 12345\n' + "x\n" * 500
    out = compress_output(raw)
    assert "ValueError" in out and "noise" not in out
    assert error_sig("ValueError: bad 12345") == "ValueError: bad N"


def test_extract_json_handles_braces_inside_strings_and_fences():
    assert extract_json('prefix ```json\n{"thought":"literal { brace }","action":{}}\n``` suffix') == {
        "thought": "literal { brace }", "action": {}
    }


@pytest.mark.parametrize("raw, message", [
    ("", "empty model response"),
    ("I will inspect the file now.", "no JSON object"),
    ('{"thought":"unfinished"', "truncated or malformed JSON object"),
    ('{"outer": {"valid": true}, broken {"thought":"x","action":{}}', "malformed JSON object"),
])
def test_extract_json_reports_distinct_invalid_responses(raw, message):
    with pytest.raises(ValueError, match=message):
        extract_json(raw)


def test_extract_json_does_not_salvage_inner_object_from_malformed_outer():
    raw = '{"wrapper": {"thought":"not an agent response"}, broken {"action":{}}'
    with pytest.raises(ValueError, match="malformed JSON object"):
        extract_json(raw)


def test_workspace_rejects_noop_edit_and_reports_noop_adoption(toy):
    from nsoh.config import HarnessConfig
    from nsoh.llm.client import ScriptedLLM
    from nsoh.workspace import Workspace
    ws = Workspace(HarnessConfig.load(toy), ScriptedLLM([{}]))
    try:
        result = ws.try_edits(
            [Edit("pkg/core.py", "    return a - b", "    return a - b")],
            title="no-op edit",
        )
        assert not result["ok"]
        assert "no-op" in result["verdicts"][0].summary.lower()
        assert not ws.commits

        adopted = ws.adopt_changes("empty adoption")
        assert not adopted["ok"]
        assert adopted["noop"]
    finally:
        ws.close()


def test_resolving_needed_test_file_adds_context_without_authorizing_edits(toy):
    from nsoh.orchestrator.machine import Orchestrator
    from nsoh.orchestrator.state import Subtask, TaskState

    harness = object.__new__(Orchestrator)
    harness.index = types.SimpleNamespace(
        find=lambda _name: [types.SimpleNamespace(id="tests/test_core.py::<module>")],
        files={"tests/test_core.py"},
    )
    state = types.SimpleNamespace(
        needs_log=["tests/test_core.py"],
        targets=set(),
        extra_ids=[],
        allowed_files=set(),
    )

    assert harness._resolve_needs(state)
    assert state.extra_ids
    assert "tests/test_core.py" not in state.allowed_files


def test_existing_test_modifications_require_explicit_allowance(tmp_path):
    old = "def test_contract():\\n    assert True\\n"
    new = "def test_contract():\\n    assert False\\n"
    base = dict(
        changes={"tests/test_contract.py": (old, new)},
        allowed_files={"tests/test_contract.py"},
        constitution=types.SimpleNamespace(protected_paths=[]),
        cfg=types.SimpleNamespace(max_changed_lines=500),
        allow_removals=False,
    )
    denied = ScopeVerifier().run(types.SimpleNamespace(**base, allow_test_edits=False))
    assert not denied.ok
    assert "test file" in denied.summary.lower()
    allowed = ScopeVerifier().run(types.SimpleNamespace(**base, allow_test_edits=True))
    assert allowed.ok


def test_new_test_file_is_allowed_but_pytest_configuration_is_not_exempt(tmp_path):
    base = dict(
        allowed_files=set(),
        constitution=types.SimpleNamespace(protected_paths=[]),
        cfg=types.SimpleNamespace(max_changed_lines=500),
        allow_removals=False,
        allow_test_edits=False,
    )
    new_test = ScopeVerifier().run(types.SimpleNamespace(
        **base, changes={"tests/test_new.py": (None, "def test_new(): pass\\n")}
    ))
    assert new_test.ok
    conftest = ScopeVerifier().run(types.SimpleNamespace(
        **base, changes={"tests/conftest.py": (None, "VALUE = 1\\n")}
    ))
    assert not conftest.ok
