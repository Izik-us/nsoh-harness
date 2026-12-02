"""Shell execution with live line streaming, timeouts and process-group kill. Stdin is closed (no interactive hangs)."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import shlex
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .textio import child_env, decode_line, scrub
from .isolation import wrap_command




def _requires_shell(command: str) -> bool:
    """Return whether shell parsing is required, ignoring metacharacters in quoted literals."""
    quote = None
    for index, char in enumerate(command):
        if quote == "'":
            if char == "'":
                quote = None
            continue
        if quote == '"':
            if char == '"':
                quote = None
            elif char == "`" or (char == "$" and index + 1 < len(command)
                                  and (command[index + 1] == "("
                                       or re.match(r"[A-Za-z_{]", command[index + 1]))):
                return True
            continue
        if char in ("'", '"'):
            quote = char
        elif char in "|&;<>`\n*?":
            return True
        elif char == "[" and "]" in command[index + 1:]:
            return True
        elif char == "$" and index + 1 < len(command) and (
            command[index + 1] == "(" or re.match(r"[A-Za-z_{]", command[index + 1])
        ):
            return True
    return False


def _requires_bash_heredoc(command: str) -> bool:
    """Detect an unquoted Bash here-document operator without matching quoted text."""
    quote = None
    escaped = False
    index = 0
    while index < len(command) - 1:
        char = command[index]
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif command[index:index + 2] == "<<":
            return True
        index += 1
    return False


def _requires_windows_shell_expansion(command: str) -> bool:
    """Detect variable and unquoted glob expansion without parsing quoted code as shell syntax."""
    variable_chars, glob_chars = [], []
    quote = None
    for char in command:
        if quote is None:
            if char in ("'", '"'):
                quote = char
            else:
                variable_chars.append(char)
                glob_chars.append(char)
        elif char == quote:
            quote = None
        elif quote == '"':
            variable_chars.append(char)
    variable_pattern = r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})"
    glob_pattern = r"[*?]|\[[!^]?[A-Za-z0-9_.-]+\]"
    return bool(re.search(variable_pattern, "".join(variable_chars)) or
                re.search(glob_pattern, "".join(glob_chars)))

@dataclass
class ShellResult:
    rc: int
    output: str
    secs: float
    timed_out: bool = False


def run_shell(cmd: str, cwd, timeout: int = 120, env: dict | None = None, on_line=None, max_bytes: int = 4_000_000) -> ShellResult:
    t0 = time.time()
    e = child_env({"PYTHONDONTWRITEBYTECODE": "1", "PAGER": "cat", "GIT_PAGER": "cat", "TERM": "dumb", **(env or {})})
    try:
        wrapped, isolated = wrap_command(cmd, Path(cwd))
        shell_required = _requires_shell(cmd)
        tokens = shlex.split(cmd, posix=True) if not shell_required else []
        if isolated and isinstance(wrapped, list):
            p = subprocess.Popen(wrapped, shell=False, cwd=str(cwd), env=e, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=(os.name == "posix"))
        elif os.name == "nt" and _requires_bash_heredoc(cmd):
            # Here-documents are Bash syntax; cmd.exe and PowerShell do not implement
            # the same input/redirection contract. Never pass them to shell=True.
            bash = shutil.which("bash")
            if not bash:
                raise OSError(
                    "This command uses Bash here-document syntax (<<), but Bash was not found. "
                    "Use write_file/create_notebook for file creation, or install Git for Windows "
                    "and ensure bash.exe is on PATH."
                )
            p = subprocess.Popen([bash, "--noprofile", "--norc", "-c", cmd], shell=False,
                                 cwd=str(cwd), env=e, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=False)
        elif shell_required and os.name == "nt" and _requires_windows_shell_expansion(cmd):
            # cmd.exe does not expand POSIX-style $VARS or globs; PowerShell does.
            powershell = shutil.which("pwsh") or shutil.which("powershell")
            if not powershell:
                raise OSError("PowerShell is required for variable/glob expansion on Windows")
            names = {a or b for a, b in re.findall(
                r"\$([A-Za-z_][A-Za-z0-9_]*)|\$\{([A-Za-z_][A-Za-z0-9_]*)\}", cmd
            )}
            bindings = []
            for name in sorted(names):
                key = next((item for item in e if item.lower() == name.lower()), None)
                if key is not None:
                    bindings.append(f"${name} = $env:{key}")
            powershell_command = "; ".join([*bindings, cmd])
            p = subprocess.Popen([powershell, "-NoProfile", "-Command", powershell_command], shell=False,
                                 cwd=str(cwd), env=e, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=False)
        elif not shell_required and tokens:
            executable = shutil.which(tokens[0], path=e.get("PATH"))
            known = os.path.basename(tokens[0]).lower() in {"python", "python.exe", "python3", "git", "git.exe",
                                                             "pytest", "pytest.exe", "ruff", "ruff.exe",
                                                             "mypy", "mypy.exe", "pip", "pip.exe"}
            if executable or known:
                p = subprocess.Popen(tokens, shell=False, cwd=str(cwd), env=e, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=(os.name == "posix"))
            else:
                p = subprocess.Popen(cmd, shell=True, cwd=str(cwd), env=e, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=(os.name == "posix"))
        else:
            p = subprocess.Popen(cmd, shell=True, cwd=str(cwd), env=e, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=(os.name == "posix"))
    except OSError as ex:
        return ShellResult(127, f"cannot start: {ex}", time.time() - t0)
    killed = {"v": False}

    def _kill():
        killed["v"] = True
        try:
            if os.name == "posix":
                os.killpg(p.pid, signal.SIGKILL)
            else:
                p.kill()
        except (OSError, ProcessLookupError):
            pass

    timer = threading.Timer(timeout, _kill)
    timer.start()
    buf, size, stream_limit_reported = [], 0, False
    try:
        for raw in iter(p.stdout.readline, b""):
            line = scrub(decode_line(raw.rstrip(b"\r\n")))
            size += len(line.encode("utf-8", errors="replace")) + 1
            if size <= max_bytes:
                buf.append(line)
                if on_line:
                    on_line(line)
            elif on_line and not stream_limit_reported:
                on_line(f"…[live output exceeded {max_bytes} bytes; further lines suppressed]")
                stream_limit_reported = True
        p.wait()
    except KeyboardInterrupt:
        _kill()
        raise
    finally:
        timer.cancel()
    out = "\n".join(buf)
    if size > max_bytes:
        out += f"\n…[output exceeded {max_bytes} bytes; the rest was discarded]"
    if killed["v"]:
        out += f"\n[TIMEOUT: killed after {timeout}s]"
    return ShellResult(124 if killed["v"] else p.returncode, out, time.time() - t0, killed["v"])
