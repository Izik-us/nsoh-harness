"""Shell execution with live line streaming, timeouts and process-group kill. Stdin is closed (no interactive hangs)."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass

from .textio import child_env, decode_line, scrub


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
        p = subprocess.Popen(cmd, shell=True, cwd=str(cwd), env=e, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, start_new_session=(os.name == "posix"))   # BYTES: decoded per line below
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
    buf, size = [], 0
    try:
        for raw in iter(p.stdout.readline, b""):
            line = scrub(decode_line(raw.rstrip(b"\r\n")))
            size += len(line) + 1
            if size <= max_bytes:
                buf.append(line)
            if on_line:
                on_line(line)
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
