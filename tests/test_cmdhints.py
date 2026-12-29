import sys

import pytest

from nsoh.core.workspace import Workspace
from nsoh.llm.client import ScriptedLLM
from nsoh.memory.manager import MemoryManager
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.utilities.cmdhints import command_hint, is_pytest_command
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions

DURATIONS_ERR = ("ERROR: usage: pytest [options] [file_or_dir] [file_or_dir] [...]\n"
                 "pytest: error: argument --durations: expected one argument\n")


@pytest.mark.parametrize("cmd,expected", [
    ("pytest --durations --verbose", True), ("python -m pytest -x", True), ("python3 -m pytest", True),
    ("cd pkg && pytest -q", True), ("FOO=1 pytest tests", True), ("py.test", True),
    ("ls pytest_cache", False), ("echo pytest_is_great", False), ("git status", False), ("", False)])
def test_is_pytest_command(cmd, expected):
    assert is_pytest_command(cmd) is expected


def test_durations_usage_error_is_explained_without_imposing_a_limit():
    h = command_hint("pytest --durations --verbose", 4, DURATIONS_ERR)
    assert "NO test ran" in h and "--durations=VALUE" in h and "run_tests" in h
    assert "not a time limit" in h and "never shortens or stops the run" in h
    assert "=10" not in h and "timeout" not in h.lower()          # no fixed number is suggested or imposed


def test_other_flag_needing_a_value_gets_the_generic_form_only():
    h = command_hint("pytest -k", 4, "pytest: error: argument -k: expected one argument\n")
    assert "`-k=VALUE`" in h and "not a time limit" not in h
    both = command_hint("pytest -x", 4, "pytest: error: argument -o/--override-ini: expected one argument\n")
    assert "`-o/--override-ini=VALUE`" in both


def test_unrecognized_missing_path_and_generic_usage_errors():
    assert "does not recognise: --nope" in command_hint("pytest --nope", 4, "pytest: error: unrecognized arguments: --nope\n")
    assert "does not exist" in command_hint("pytest nowhere", 4, "ERROR: file or directory not found: nowhere\n")
    assert "usage message above" in command_hint("pytest --weird", 4, "something else entirely\n")


def test_timeout_hint_names_the_tool_limit_not_the_tests():
    h = command_hint("pytest tests", 124, "...\n[TIMEOUT: killed after 120s]")
    assert "shell tool's own time limit (120s)" in h and "larger `timeout`" in h and "test_timeout" in h
    assert "shell tool's own time limit" in command_hint("python -m pytest", 124, "no marker here")


def test_timeout_hint_at_the_maximum_does_not_suggest_a_bigger_timeout():
    h = command_hint("pytest tests", 124, "...\n[TIMEOUT: killed after 1800s]")
    assert "(1800s)" in h and "already the longest" in h and "split the suite" in h
    assert "larger `timeout`" not in h


def test_no_tests_collected_hint():
    assert "collected no tests" in command_hint("pytest -k nothing", 5, "no tests ran in 0.01s")


@pytest.mark.parametrize("cmd,rc,out", [
    ("pytest", 0, "3 passed"), ("pytest", 1, "1 failed"), ("ls", 4, DURATIONS_ERR), ("git log", 124, "[TIMEOUT: killed after 5s]"),
    ("echo hi", 5, "x")])
def test_silent_when_not_applicable(cmd, rc, out):
    assert command_hint(cmd, rc, out) == ""


def test_shell_tool_appends_the_hint_after_the_real_error(toy):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{}])
    ws = Workspace(cfg, llm)
    ctx = ToolContext(ws, MemoryManager(cfg), cfg, llm, perms=Permissions(None, mode="auto"))
    reg = default_registry()
    r = reg.call("shell", {"command": f"{sys.executable} -m pytest --durations --verbose"}, ctx)
    assert not r.ok and "expected one argument" in r.output and "exit 4" in r.output
    assert r.output.rstrip().splitlines()[-1].startswith("[hint] ") and "--durations=VALUE" in r.output
    good = reg.call("shell", {"command": f"{sys.executable} -m pytest --version"}, ctx)
    assert "[hint]" not in good.output                                                 # nothing added to a normal run
    ws.close()
