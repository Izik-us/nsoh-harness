"""Plain-language hints for the commonest pytest failures that come from HOW pytest was invoked, not from the code.

A local model that improvises a command line (`pytest --durations --verbose`) gets pytest's terse usage error and has to
guess the fix. This module turns the failure into one short, specific hint the `shell` tool appends to its result.

Pure functions, no I/O. It never rewrites or retries a command, and it never imposes a time limit or any other option:
it only explains what happened and what is valid.
"""
from __future__ import annotations

import re

_PYTEST_CMD = re.compile(r"(?:^|[\s;&|(])(?:pytest|py\.test)(?=\s|$)|\s-m\s+pytest\b")
_NEEDS_VALUE = re.compile(r"argument ((?:-{1,2}[\w-]+)(?:/-{1,2}[\w-]+)*): expected (?:one|at least one|\d+) arguments?")
_UNRECOGNIZED = re.compile(r"unrecognized arguments?: ([^\n]+)")
_KILLED_AFTER = re.compile(r"killed after (\d+)s")
SHELL_MAX_TIMEOUT = 1800     # keep in sync with the cap in tools/builtin.py::shell
_RUN_TESTS = "or use the `run_tests` tool, which builds a valid pytest command from test paths (pass/fail only)"


def is_pytest_command(command: str) -> bool:
    return bool(_PYTEST_CMD.search(command or ""))


def command_hint(command: str, rc: int, output: str) -> str:
    """-> one hint line (possibly empty). Only ever speaks about a FAILED pytest command."""
    if rc == 0 or not is_pytest_command(command):
        return ""
    out = output or ""
    if rc == 4:
        m = _NEEDS_VALUE.search(out)
        if m:
            flag = m.group(1)
            text = (f"pytest exited 4 (command-line usage error), so NO test ran. `{flag}` takes a value: write it as "
                    f"`{flag}=VALUE` in one token (a value that starts with `-` is read as another option).")
            if flag.split("/")[0] == "--durations":
                text += (" For `--durations=N`, N is how MANY of the slowest tests to list, not a time limit; "
                         "`--durations=0` lists all of them. It never shortens or stops the run.")
            return text + f" `pytest --help` lists valid options; {_RUN_TESTS}."
        m = _UNRECOGNIZED.search(out)
        if m:
            return (f"pytest exited 4 (command-line usage error), so NO test ran. It does not recognise: {m.group(1).strip()[:120]}. "
                    f"The option may belong to a plugin that is not installed; `pytest --help` lists valid options; {_RUN_TESTS}.")
        if "file or directory not found" in out:
            return ("pytest exited 4, so NO test ran: a path you gave does not exist in this workspace. Paths are relative to the "
                    "repository root; check them with `list_dir` or `find_files`.")
        return (f"pytest exited 4 (command-line usage error), so NO test ran. Read the usage message above, fix the options "
                f"(`pytest --help`), {_RUN_TESTS}.")
    if rc == 124 or "[TIMEOUT: killed after" in out:
        m = _KILLED_AFTER.search(out)
        limit = int(m.group(1)) if m else None
        shown = f" ({limit}s)" if limit else ""
        base = (f"pytest was stopped by the shell tool's own time limit{shown}; that says nothing about whether the tests pass. ")
        if limit is not None and limit >= SHELL_MAX_TIMEOUT:
            return (base + "That is already the longest the shell tool allows, so a bigger `timeout` will not help: run fewer paths "
                    "per call, narrow with `-k`, or split the suite into several runs. The `run_tests` tool has its own, separate "
                    "limit (`test_timeout`).")
        return (base + f"For a long suite: give `shell` a larger `timeout` argument (the tool caps it at {SHELL_MAX_TIMEOUT}), run "
                "fewer paths or narrow with `-k`, or use the `run_tests` tool (its own, separate limit, `test_timeout`).")
    if rc == 5:
        return ("pytest exited 5: it collected no tests, so nothing was verified. The path or `-k` expression selected nothing; "
                "check them with `list_dir` / `find_files`.")
    return ""
