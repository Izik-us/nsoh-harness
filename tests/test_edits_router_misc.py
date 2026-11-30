import pytest

from nsoh.llm.client import extract_json, validate
from nsoh.orchestrator.router import Action, Signals, decide
from nsoh.patching.edits import Edit, EditError, apply_edits, diff_symbols
from nsoh.schemas import EDIT_SCHEMA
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
