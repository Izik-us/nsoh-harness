"""Shell execution with live line streaming, timeouts and process-group kill. Stdin is closed (no interactive hangs)."""
from __future__ import annotations

import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from .isolation import wrap_command
from .textio import child_env, decode_line, scrub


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


def _detect_windows_shell(command: str) -> str | None:
    """Identify the shell whose syntax is explicit in a Windows command."""
    stripped = command.lstrip()
    try:
        first = shlex.split(stripped, posix=False)[0].lower()
    except (IndexError, ValueError):
        first = ""
    first = os.path.basename(first).lower().removesuffix(".exe")
    if first in {"bash", "sh", "dash", "ksh", "zsh"}:
        return "bash"
    if first in {"pwsh", "powershell"}:
        return "powershell"
    if first in {"cmd"}:
        return "cmd"
    if _requires_bash_heredoc(command) or re.search(
        r"(?:^|[\s;&|])(?:export|source|alias|function)\b|(?:^|[\s;&|])(?:cat|grep|awk|sed|ls|find|chmod|touch|cp|mv|rm|mkdir|printf|head|tail|wc)\b",
        command,
    ):
        return "bash"
    if re.search(
        r"\$env:|(?:^|[\s;&|])(?:Get|Set|Remove|New|Select|Where|ForEach|Invoke|Write)-[A-Za-z]+(?:\b|$)",
        command,
        flags=re.IGNORECASE,
    ):
        return "powershell"
    if re.search(r"%[A-Za-z_][A-Za-z0-9_]*%|![A-Za-z_][A-Za-z0-9_]*!", command) or re.search(
        r"(?:^|[\s;&|])(?:dir|copy|move|del|ren|set|echo|type|pause|cls|chcp|tasklist|taskkill)\b",
        command,
        flags=re.IGNORECASE,
    ):
        return "cmd"
    return None


def _windows_shell_path(name: str) -> str | None:
    if name == "powershell":
        return shutil.which("pwsh") or shutil.which("powershell")
    return shutil.which(name)


def _windows_shell_usable(name: str, path: str) -> bool:
    """Check that the executable starts, not only that PATH can resolve it."""
    if name == "bash":
        argv = [path, "--version"]
    elif name == "cmd":
        argv = [path, "/d", "/c", "exit", "0"]
    else:
        argv = [path, "-NoProfile", "-Command", "exit 0"]
    try:
        return subprocess.run(argv, capture_output=True, timeout=3, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _select_windows_shell(command: str) -> tuple[str, str] | None:
    """Return an installed Windows shell, falling back to Windows PowerShell."""
    detected = _detect_windows_shell(command)
    candidates = [detected] if detected else []
    candidates.append("powershell")
    for name in candidates:
        path = _windows_shell_path(name)
        if path and _windows_shell_usable(name, path):
            return name, path
    return None


def _powershell_command(command: str) -> str:
    """Make a quoted executable path callable by PowerShell's -Command parser."""
    stripped = command.lstrip()
    if re.match(r"""^(?:["'][A-Za-z]:[\\/]|["'](?:/|\.{1,2}[\\/]))""", stripped):
        return "& " + command
    return command


def _windows_posix_compat(command: str) -> str | list[str] | None:
    """Translate the small POSIX command subset needed by repository workflows on Windows."""
    if os.name != "nt":
        return None
    if _requires_bash_heredoc(command):
        return None
    try:
        argv = shlex.split(command, posix=True)
    except ValueError:
        return None
    if not argv:
        return None
    name = os.path.basename(argv[0]).lower()
    if name == "cat" and len(argv) >= 2:
        code = (
            "import pathlib,sys;"
            "sys.stdout.write(''.join(pathlib.Path(p).read_text(errors='replace') for p in sys.argv[1:]))"
        )
        return [sys.executable, "-c", code, *argv[1:]]
    if name == "mkdir" and len(argv) >= 3:
        flags = [a for a in argv[1:] if a.startswith("-")]
        paths = [a for a in argv[1:] if not a.startswith("-")]
        if paths and flags and all(f in ("-p", "-pv", "-vp", "--parents", "-v") for f in flags) and any(f != "-v" for f in flags):
            code = "import os,sys;[os.makedirs(p,exist_ok=True) for p in sys.argv[1:]]"
            return [sys.executable, "-c", code, *paths]
    if name == "sed" and len(argv) >= 4 and argv[1] in ("-i", "-i.bak"):
        expression = argv[2]
        if len(expression) >= 4 and expression[0] == "s":
            delimiter = expression[1]
            parts = expression[2:].split(delimiter)
            if len(parts) >= 2:
                old, new = parts[0], parts[1]
                flags = parts[2] if len(parts) > 2 else ""
                code = (
                    "import pathlib,re,sys;"
                    "p=pathlib.Path(sys.argv[1]); s=p.read_text(errors='replace');"
                    "count=0 if sys.argv[4]=='g' else 1;"
                    "s=re.sub(re.escape(sys.argv[2]),lambda m:sys.argv[3],s,count=count);"
                    "p.write_text(s)"
                )
                return [sys.executable, "-c", code, *argv[3:], old, new, flags]
    return None


_READ_CHUNK = 64 * 1024      # no single read from the child may exceed this
_CAP_GRACE_SECS = 1.0        # time a process gets to finish after its output passed the cap


@dataclass
class ShellResult:
    rc: int
    output: str
    secs: float
    timed_out: bool = False


def run_shell(cmd: str | list[str], cwd, timeout: int = 1800, env: dict | None = None, on_line=None,
              max_bytes: int = 4_000_000, input_handler=None, isolate: bool = True,
              mode: str = "sandbox") -> ShellResult:
    """Run a command, streaming output. ``mode`` is the shell tool's ``where``: "repo" commands are explicitly
    approved, run in the real working tree and are never wrapped (see ``isolation.wrap_command``)."""
    t0 = time.time()
    e = child_env({"PYTHONDONTWRITEBYTECODE": "1", "PAGER": "cat", "GIT_PAGER": "cat", "TERM": "dumb", **(env or {})})
    try:
        argv = not isinstance(cmd, str)
        command = shlex.join(cmd) if argv else cmd
        if not argv:
            compat = _windows_posix_compat(command)
            if compat is not None:
                argv, cmd = True, compat
                command = shlex.join(compat)
        if isolate and mode != "repo":
            wrapped, isolated = wrap_command(command, Path(cwd))
        else:
            wrapped, isolated = (cmd if argv else command), False
        shell_required = False if argv else _requires_shell(command)
        tokens = list(cmd) if argv else shlex.split(command, posix=True) if not shell_required else []
        if isolated and isinstance(wrapped, list):
            p = subprocess.Popen(cast(Any, wrapped), shell=False, cwd=str(cwd), env=e, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=(os.name == "posix"))
        elif not argv and os.name == "nt":
            selected = _select_windows_shell(command)
            if selected is None:
                raise OSError("Windows PowerShell was not found on PATH")
            shell_name, shell_path = selected
            if shell_name == "bash":
                p = subprocess.Popen(cast(Any, [shell_path, "--noprofile", "--norc", "-c", command]), shell=False,
                                     cwd=str(cwd), env=e, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=False)
            elif shell_name == "cmd":
                p = subprocess.Popen(cast(Any, [shell_path, "/d", "/s", "/c", command]), shell=False,
                                     cwd=str(cwd), env=e, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=False)
            else:
                powershell_command = _powershell_command(command)
                if shell_required and _requires_windows_shell_expansion(command):
                    command_text = command if isinstance(command, str) else " ".join(command)
                    names = {a or b for a, b in re.findall(
                        r"\$([A-Za-z_][A-Za-z0-9_]*)|\$\{([A-Za-z_][A-Za-z0-9_]*)\}", command_text
                    )}
                    bindings = []
                    for name in sorted(names):
                        key = next((item for item in e if item.lower() == name.lower()), None)
                        if key is not None:
                            bindings.append(f"${name} = $env:{key}")
                    powershell_command = "; ".join([*bindings, powershell_command])
                powershell_command = (
                    f"{powershell_command}; "
                    "if ($LASTEXITCODE -ne $null) { exit $LASTEXITCODE }"
                )
                p = subprocess.Popen([shell_path, "-NoProfile", "-Command", powershell_command], shell=False,
                                     cwd=str(cwd), env=e, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=False)
        elif not shell_required and tokens:
            executable = shutil.which(tokens[0], path=e.get("PATH"))
            known = os.path.basename(tokens[0]).lower() in {"python", "python.exe", "python3", "git", "git.exe",
                                                             "pytest", "pytest.exe", "ruff", "ruff.exe",
                                                             "mypy", "mypy.exe", "pip", "pip.exe"}
            if argv or executable or known:
                p = subprocess.Popen(tokens, shell=False, cwd=str(cwd), env=e, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=(os.name == "posix"))
            else:
                p = subprocess.Popen(command, shell=True, cwd=str(cwd), env=e, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     start_new_session=(os.name == "posix"))
        else:
            p = subprocess.Popen(command, shell=True, cwd=str(cwd), env=e, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=(os.name == "posix"))
    except OSError as ex:
        return ShellResult(127, f"cannot start: {ex}", time.time() - t0)
    child_stdin = getattr(p, "stdin", None)
    if input_handler is None and child_stdin is not None:
        # Closing a pipe delivers EOF without relying on /dev/null being mounted.
        child_stdin.close()
    killed = {"v": False}
    capped = {"v": False}

    def _kill_group():
        try:
            if os.name == "posix":
                os.killpg(p.pid, signal.SIGKILL)
            else:
                p.kill()
        except (OSError, ProcessLookupError):
            pass

    def _kill():
        killed["v"] = True
        _kill_group()

    deadline = time.monotonic() + timeout
    timer = threading.Timer(timeout, _kill)
    timer.start()
    buf, size, stream_limit_reported = [], 0, False

    def over_cap() -> bool:
        return size > max_bytes

    def record(raw):
        nonlocal size, stream_limit_reported
        line = scrub(decode_line(raw.rstrip(b"\r\n")))
        size += len(line.encode("utf-8", errors="replace")) + 1
        if size <= max_bytes:
            buf.append(line)
            if on_line:
                on_line(line)
        elif on_line and not stream_limit_reported:
            on_line(f"…[live output exceeded {max_bytes} bytes; further lines suppressed]")
            stream_limit_reported = True

    try:
        if input_handler is None:
            stdout = p.stdout
            assert stdout is not None
            partial = bytearray()
            while True:
                # Bounded reads: a single huge line never sits in memory beyond the cap plus one chunk.
                raw = stdout.readline(_READ_CHUNK)
                if not raw:
                    break
                partial.extend(raw)
                if partial.endswith(b"\n") or size + len(partial) > max_bytes:
                    record(bytes(partial))
                    partial.clear()
                if over_cap():
                    capped["v"] = True
                    break
            if partial:
                record(bytes(partial))
            if capped["v"]:
                # Stop reading. A process that already wrote everything exits normally; one that keeps
                # writing gets a broken pipe, and anything still running after the grace period is killed.
                try:
                    stdout.close()
                except OSError:
                    pass
        else:
            # Bytewise reads expose flushed prompts that do not end in a newline.
            events = queue.Queue()
            stop_reading = threading.Event()
            def reader():
                try:
                    while not stop_reading.is_set():
                        stdout = p.stdout
                        assert stdout is not None
                        chunk = os.read(stdout.fileno(), 1)
                        if not chunk:
                            break
                        events.put(chunk)
                except OSError:
                    pass
                finally:
                    events.put(None)
            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            pending = bytearray()
            eof = False
            while not eof or p.poll() is None:
                try:
                    item = events.get(timeout=0.20)
                except queue.Empty:
                    item = b""
                if item is None:
                    eof = True
                elif item:
                    pending.extend(item)
                    while b"\n" in pending:
                        line, _, rest = pending.partition(b"\n")
                        pending = bytearray(rest)
                        record(line)
                    if len(pending) >= _READ_CHUNK:
                        record(bytes(pending))
                        pending.clear()
                    if over_cap():
                        capped["v"] = True
                        stop_reading.set()
                        break
                    continue
                if pending:
                    candidate = pending.decode("utf-8", "replace").strip()
                    promptish = bool(re.search(
                        r"(?i)(?:enter|input|provide|type|select|choose|name|value|password|passphrase|continue|confirm|press|option|number|temperature|product).{0,100}[:?]\s*$",
                        candidate,
                    ))
                    if promptish:
                        prompt = candidate
                        record(bytes(pending))
                        pending.clear()
                        # Pause the child timeout while the agent/user decides.
                        timer.cancel()
                        wait_started = time.monotonic()
                        try:
                            answer = input_handler(prompt)
                        except Exception as exc:
                            answer = None
                            record(f"[NSOH input broker error: {type(exc).__name__}: {exc}]".encode())
                        deadline += time.monotonic() - wait_started
                        remaining = max(0.0, deadline - time.monotonic())
                        timer = threading.Timer(remaining, _kill)
                        timer.start()
                        if answer is None:
                            child_stdin = getattr(p, "stdin", None)
                            if child_stdin is not None:
                                child_stdin.close()
                            _kill()
                            record(b"[NSOH input cancelled or unavailable]")
                            break
                        try:
                            child_stdin = getattr(p, "stdin", None)
                            if child_stdin is None:
                                raise BrokenPipeError("process has no open stdin channel")
                            child_stdin.write((str(answer) + "\n").encode("utf-8"))
                            child_stdin.flush()
                        except (BrokenPipeError, OSError):
                            record(b"[process closed its input channel before the answer could be delivered]")
                            _kill()
                            break
                    elif eof:
                        record(bytes(pending))
                        pending.clear()
            if pending and not capped["v"]:
                record(bytes(pending))
            if not capped["v"]:
                thread.join(timeout=1)
        if capped["v"]:
            try:
                p.wait(timeout=_CAP_GRACE_SECS)
            except subprocess.TimeoutExpired:
                capped["killed"] = True
                _kill_group()
        p.wait()
    except KeyboardInterrupt:
        _kill()
        raise
    finally:
        timer.cancel()
        child_stdin = getattr(p, "stdin", None)
        if child_stdin is not None:
            try:
                child_stdin.close()
            except OSError:
                pass
    out = "\n".join(buf)
    if size > max_bytes:
        out += f"\n…[output exceeded {max_bytes} bytes; the rest was discarded]"
    if capped["v"] and (capped.get("killed") or p.returncode != 0):
        out += f"\n[OUTPUT CAP: the command was stopped for exceeding the {max_bytes}-byte output cap]"
    if killed["v"]:
        out += f"\n[TIMEOUT: killed after {timeout}s]"
    return ShellResult(124 if killed["v"] else p.returncode, out, time.time() - t0, killed["v"])
