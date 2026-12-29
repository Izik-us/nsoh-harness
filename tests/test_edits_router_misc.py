from pathlib import Path

import pytest

from nsoh.core.schemas import EDIT_SCHEMA
from nsoh.llm.client import extract_json, validate
from nsoh.orchestrator.router import Action, Signals, decide
from nsoh.patching import edits as edit_module
from nsoh.patching.edits import Edit, EditError, apply_edits, diff_symbols
from nsoh.verify.base import Verdict, verification_confidence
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


@pytest.mark.parametrize("sig,expected", [
    (Signals("tests", repairs=1, same_error_twice=False, confidence=0.2), Action.WIDEN),  # low confidence => widen
    (Signals("tests", repairs=2, confidence=0.1, decomposed=False, widen=0), Action.WIDEN),  # widen budget still available
    (Signals("tests", repairs=2, confidence=0.1, decomposed=False, widen=2), Action.DECOMPOSE),  # widen exhausted => decompose
    (Signals("tests", repairs=2, confidence=0.1, decomposed=True, widen=2), Action.ESCALATE),  # decomposed + very low => escalate
    (Signals("syntax", repairs=2, confidence=0.1, widen=2, decomposed=False), Action.DECOMPOSE),
    (Signals("noop", retries=3, confidence=0.1, widen=2, decomposed=False), Action.DECOMPOSE),
])
def test_router_confidence_drives_widen_decompose_escalate(sig, expected):
    assert decide(sig) == expected


def test_verification_confidence_basic():
    total = 5
    passed = [Verdict("syntax", True), Verdict("scope", True), Verdict("lint", True)]
    conf = verification_confidence(passed, total, failure_kind="tests")
    assert 0.0 <= conf <= 1.0
    low = verification_confidence([Verdict("syntax", False, summary="bad")], total, failure_kind="syntax", same_error_twice=True)
    highish = verification_confidence([Verdict("syntax", True), Verdict("tests", True)], 2, failure_kind="")
    assert low < conf < highish
    env = verification_confidence([Verdict("tests", False, status="NOT RUN", summary="missing tool")], total, failure_kind="tests")
    assert env <= 0.2
