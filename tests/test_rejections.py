import json
import os
import subprocess
import sys
import types

from nsoh.core.workspace import Workspace
from nsoh.llm.client import ScriptedLLM
from nsoh.memory.manager import MemoryManager
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.utilities import shell as shell_module
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions
from nsoh.utilities.rejections import (
    RejectionLog,
    footer,
    gone_note,
    key_reason,
    signature,
)
from nsoh.verify.base import Verdict

PYTEST_OUT = """\
>           assert status[f"PHS-{n:02d}"] == "DONE", f"..."
E           AssertionError: nsoh/web/tools.py belongs to phase W7, but the CURRENT phase is W0
E           assert 'TODO' == 'DONE'
FAILED tests/test_x.py::test_modules
"""


def bad(name="contracts", summary="web-trace: FAILED", detail=""):
    return [Verdict(name, False, summary=summary, detail=detail)]


def test_key_reason_is_the_assertion_message_not_the_code_line():
    assert key_reason(PYTEST_OUT).startswith("AssertionError: nsoh/web/tools.py belongs to phase W7")
    assert key_reason("E   assert 1 == 2\nnothing else") == "assert 1 == 2"
    assert key_reason("plain\nlast line") == "last line" and key_reason("") == ""
    assert len(key_reason("E   AssertionError: " + "x" * 900, 80)) <= 80


def test_signature_blurs_numbers_so_the_same_rejection_matches():
    a = signature(bad(detail="E   AssertionError: line 12 broke at step 3"))
    b = signature(bad(detail="E   AssertionError: line 99 broke at step 7"))
    assert a == b and signature(bad("syntax", "f.py: SyntaxError line 4: x")) != a


def test_footer_says_what_became_of_the_edit_and_escalates_on_repeats():
    f1 = footer(["nsoh/web/tools.py"], ["nsoh/web/tools.py"], bad(), 1)
    assert "NOT APPLIED" in f1 and "nsoh/web/tools.py does NOT exist" in f1 and "contract rejected this edit" in f1
    assert "REPEATED" not in f1 and "STOP" not in f1
    assert "REPEATED REJECTION (2nd time" in footer(["a.py"], [], bad(), 2) and "a.py is exactly as before" in footer(["a.py"], [], bad(), 2)
    assert "STOP: this has now been rejected 3 times" in footer(["a.py"], ["a.py"], bad(), 3) and "ask_user" in footer(["a.py"], [], bad(), 4)
    assert "PROTECTED" in footer(["nsoh/shell.py"], [], bad("scope", "[scope] nsoh/shell.py is a protected path"), 1)
    assert "syntax error" in footer(["a.py"], ["a.py"], bad("syntax", "a.py: SyntaxError line 3: x"), 1)
    assert "A test failed" in footer(["a.py"], [], bad("tests", "1 failed"), 1)


def test_log_counts_repeats_remembers_vanished_files_and_forgets_on_success():
    log = RejectionLog()
    assert log.rejected(["a.py"], "sig", "why", ["a.py"]) == 1 and log.rejected(["a.py"], "sig", "why", ["a.py"]) == 2
    assert log.rejected(["a.py"], "other", "why", ["a.py"]) == 1                       # a different reason counts separately
    note = gone_note(log, "a.py")
    assert "does not exist" in note and "REJECTED and rolled back (3x)" in note and "Last reason: why" in note
    assert gone_note(log, "b.py") == "" and gone_note(None, "a.py") == ""
    log.accepted(["a.py"])
    assert gone_note(log, "a.py") == "" and log.rejected(["a.py"], "sig", "why", []) == 1


def make(toy, constitution):
    (toy / ".nsoh" / "constitution.json").write_text(json.dumps(constitution))
    (toy / "contract_fail.py").write_text("import pathlib, sys\np = pathlib.Path('pkg/newmod.py')\n"
                                          "if p.exists() and 'BAD' in p.read_text():\n"
                                          "    print('E   AssertionError: custom reason 7')\n    sys.exit(1)\n")
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{}])
    ws = Workspace(cfg, llm)
    return ws, ToolContext(ws, MemoryManager(cfg), cfg, llm, perms=Permissions(None)), default_registry()


def test_rejected_contract_gives_reason_hint_and_the_fact_that_nothing_exists(toy):
    ws, ctx, reg = make(toy, {"contracts": [{"name": "guard", "cmd": ["python", "contract_fail.py"], "applies_to": ["pkg/*"],
                                             "hint": "work on the open rows of the current phase instead"}]})
    out = [reg.call("write_file", {"path": "pkg/newmod.py", "content": "X = 'BAD'\n"}, ctx).output for _ in range(3)]
    first = out[0]
    assert first.startswith("REJECTED and rolled back") and "contract guard FAILED: AssertionError: custom reason 7" in first
    assert "what to do: work on the open rows of the current phase instead" in first
    assert "NOT APPLIED" in first and "pkg/newmod.py does NOT exist" in first and "REPEATED" not in first
    assert "REPEATED REJECTION (2nd time" in out[1] and "STOP: this has now been rejected 3 times" in out[2]
    missing = reg.call("read_file", {"path": "pkg/newmod.py"}, ctx)
    assert not missing.ok and "REJECTED and rolled back (3x)" in missing.output and "custom reason 7" in missing.output
    assert not (ws.sb.path / "pkg" / "newmod.py").exists()
    ws.close()


def test_a_later_accepted_edit_clears_the_memory_of_the_rejection(toy):
    ws, ctx, reg = make(toy, {"contracts": [{"name": "guard", "cmd": ["python", "contract_fail.py"], "applies_to": ["pkg/*"]}]})
    rejected = reg.call("write_file", {"path": "pkg/newmod.py", "content": "X = 'BAD'\n"}, ctx)
    assert not rejected.ok and "what to do" not in rejected.output and "NOT APPLIED" in rejected.output
    assert "REJECTED and rolled back (1x)" in reg.call("read_file", {"path": "pkg/newmod.py"}, ctx).output
    accepted = reg.call("write_file", {"path": "pkg/newmod.py", "content": "X = 'fine'\n"}, ctx)
    assert accepted.ok and "NOT APPLIED" not in accepted.output
    assert reg.call("read_file", {"path": "pkg/newmod.py"}, ctx).ok and ws.rejections.gone == {}
    again = reg.call("write_file", {"path": "pkg/newmod.py", "content": "X = 'BAD'\n"}, ctx)
    assert "REPEATED" not in again.output                                              # the counter started over
    ws.close()


def test_contract_without_hint_still_explains_and_syntax_errors_show_the_source(toy):
    ws, ctx, reg = make(toy, {})
    src = 'def f():\n    """unterminated\n    return 1\n\ndef g():\n    return 2\n'
    r = reg.call("write_file", {"path": "pkg/broken.py", "content": src}, ctx)
    assert not r.ok and "SyntaxError" in r.output and "|" in r.output and ">    2 |" in r.output
    assert "Fix the syntax error" in r.output and "pkg/broken.py does NOT exist" in r.output
    ws.close()


def test_protected_paths_are_called_protected_not_retried(toy):
    ws, ctx, reg = make(toy, {"protected_paths": ["pkg/core.py"]})
    r = reg.call("edit", {"edits": [{"file": "pkg/core.py", "search": "return a - b", "replace": "return a + b"}]}, ctx)
    assert not r.ok and "is a protected path" in r.output and "PROTECTED:" in r.output and "pkg/core.py is exactly as before" in r.output
    ws.close()


def test_windows_mkdir_p_is_translated_instead_of_reaching_cmd_exe(monkeypatch, tmp_path):
    with monkeypatch.context() as m:
        m.setattr(shell_module, "os", types.SimpleNamespace(name="nt", path=os.path))
        argv = shell_module._windows_posix_compat("mkdir -p nsoh/web tests/x")
        assert argv[0] == sys.executable and argv[-2:] == ["nsoh/web", "tests/x"]
        assert shell_module._windows_posix_compat("mkdir -pv a/b")[-1] == "a/b"
        assert shell_module._windows_posix_compat("mkdir plain") is None                # cmd.exe handles this one itself
        assert shell_module._windows_posix_compat("mkdir -p") is None
        assert shell_module._windows_posix_compat("mkdir -x a") is None
    done = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert done.returncode == 0 and done.stdout == "" and (tmp_path / "nsoh" / "web").is_dir() and (tmp_path / "tests" / "x").is_dir()
    assert subprocess.run(argv, cwd=tmp_path, check=False).returncode == 0                               # idempotent like mkdir -p
