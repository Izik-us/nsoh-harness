"""Live stdin broker for Python execution.

The child process emits a private line protocol for builtins.input(); ordinary
stdout/stderr remain separate and are drained concurrently to avoid pipe deadlocks.
"""
from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

_PREFIX = "__NSOH_INPUT_REQUEST__:"
_SECRET = re.compile(r"\b(password|passphrase|secret|pin|api[_ -]?key|access[_ -]?token|credit.?card|cvv)\b", re.I)
_CONFIRM = re.compile(r"\b(confirm|are you sure|delete|remove|overwrite|format|drop table|proceed|continue|approve|approval|yes/no|y/n)\b", re.I)
_REDACT = re.compile(r"(?i)(\b(?:api[_ -]?key|password|passwd|secret|access[_ -]?token|refresh[_ -]?token|credential)\b\s*[:=]\s*)([^\s,;]+)")
_BEARER = re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+")
_HIGH_ENTROPY = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_]{20,})\b")

def _redact_context(value: str) -> str:
    value = _REDACT.sub(r"\1<redacted>", str(value or ""))
    value = _BEARER.sub(r"\1<redacted>", value)
    return _HIGH_ENTROPY.sub("<redacted-token>", value)


@dataclass
class InteractiveResult:
    returncode: int
    output: str
    input_count: int = 0
    error: str = ""


def _bootstrap(code: str) -> str:
    # The wrapper is executed in the child; the user's code runs as __main__.
    return r"""
import builtins, json, sys, traceback
_PREFIX = "__NSOH_INPUT_REQUEST__:"
def _nsoh_request(prompt="", secret=False):
    if prompt:
        (sys.stderr if secret else sys.stdout).write(str(prompt))
        (sys.stderr if secret else sys.stdout).flush()
    sys.stdout.write("\n" + _PREFIX + json.dumps({"prompt": str(prompt), "secret": bool(secret)}, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    value = sys.stdin.readline()
    if value == "":
        raise EOFError("NSOH input broker closed stdin")
    return value.rstrip("\r\n")
def _nsoh_input(prompt=""):
    return _nsoh_request(prompt, False)
def _nsoh_getpass(prompt="Password: ", stream=None):
    return _nsoh_request(prompt, True)
builtins.input = _nsoh_input
try:
    import getpass
    getpass.getpass = _nsoh_getpass
except Exception:
    pass
_code = """ + repr(code) + r"""
try:
    exec(compile(_code, "<nsoh-python-eval>", "exec"), {"__name__": "__main__", "__file__": "<nsoh-python-eval>"})
except SystemExit:
    raise
except BaseException:
    traceback.print_exc()
    raise
"""


def _model_answer(llm, prompt: str, task: str, code: str) -> str | None:
    if llm is None:
        return None
    schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["answer", "ask_user"]},
            "value": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["action", "value", "reason"],
        "additionalProperties": False,
    }
    messages = [
        {"role": "system", "content": (
            "You are NSOH's runtime input broker. Answer a program input only when the "
            "intended value is unambiguously established by the user's task and code. "
            "Never invent personal data, credentials, destructive confirmations, or "
            "external facts. If uncertain, choose ask_user. Return the exact input string."
        )},
        {"role": "user", "content": (
            f"User task:\n{_redact_context(task[-5000:])}\n\nProgram (truncated):\n{_redact_context(code[:8000])}\n\n"
            f"Program input prompt:\n{prompt}\n\n"
            "Can this be answered safely and unambiguously from the supplied context?"
        )},
    ]
    try:
        result = llm.chat(messages, schema=schema, temperature=0.0, max_tokens=160,
                          purpose="input_broker")
        data = result.data if result and result.ok else None
        if data is None and result and result.ok:
            from ..llm.client import extract_json
            data = extract_json(result.text)
        if isinstance(data, dict) and data.get("action") == "answer" and isinstance(data.get("value"), str):
            return data["value"]
    except Exception:
        pass
    return None


class InputBroker:
    """Shared answer policy for Python, Jupyter and terminal execution transports."""

    def __init__(self, *, ask=None, llm=None, task: str = "", code: str = "", emit=None):
        self.ask, self.llm = ask, llm
        self.task, self.code, self.emit = str(task or ""), str(code or ""), emit
        self.input_count = 0

    def resolve(self, prompt: str = "", *, secret: bool = False, source: str = "execution") -> str | None:
        prompt = str(prompt or "")
        self.input_count += 1
        if self.emit:
            self.emit("input_request", {"prompt": prompt, "request": self.input_count, "source": source})
        user_only = secret or bool(_SECRET.search(prompt) or _CONFIRM.search(prompt))
        answer = None if user_only else _model_answer(self.llm, prompt, self.task, self.code)
        answer_source = "agent" if answer is not None else "user"
        if answer is None:
            if self.ask is None:
                return None
            try:
                answer = self.ask(prompt or f"The {source} process needs input.", [])
            except Exception:
                return None
        if answer is not None and self.emit:
            self.emit("input_response", {"request": self.input_count,
                                         "source": "user" if user_only else answer_source})
        return None if answer is None else str(answer)


def _kill_tree(proc) -> None:
    """Kill the child and, on POSIX, every process it started in its process group."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def run_interactive_python(code: str, cwd, timeout: int = 60, env: dict | None = None,
                           ask: Callable | None = None, llm=None, task: str = "",
                           emit: Callable | None = None, broker: InputBroker | None = None) -> InteractiveResult:
    """Run Python while servicing builtins.input() in the same live process.

    Secrets and confirmation/destructive prompts are always user-only. If no
    human callback is available, unresolved prompts fail closed instead of
    silently supplying an invented value.
    """
    broker = broker or InputBroker(ask=ask, llm=llm, task=task, code=code, emit=emit)
    child_env = os.environ.copy()
    if env:
        child_env.update({str(k): str(v) for k, v in env.items()})
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", _bootstrap(code)],
            cwd=str(cwd), env=child_env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            start_new_session=(os.name == "posix"),
        )
    except (OSError, ValueError) as exc:
        return InteractiveResult(127, "", error=f"could not start Python: {exc}")

    events: queue.Queue = queue.Queue()
    output: list[str] = []
    input_count = 0

    def drain(stream, kind):
        try:
            for raw in iter(stream.readline, b""):
                events.put((kind, raw.decode("utf-8", "replace")))
        finally:
            events.put((kind + "_eof", ""))

    threads = [
        threading.Thread(target=drain, args=(proc.stdout, "stdout"), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, "stderr"), daemon=True),
    ]
    for thread in threads:
        thread.start()

    task_deadline = time.monotonic() + max(1, timeout)
    eof = set()
    try:
        while len(eof) < 2 or proc.poll() is None:
            remaining = task_deadline - time.monotonic()
            if remaining <= 0:
                _kill_tree(proc)
                returncode = 124
                output.append(f"\nTIMEOUT after {timeout}s")
                break
            try:
                kind, line = events.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if kind.endswith("_eof"):
                eof.add(kind[:-4])
                continue
            if kind == "stderr":
                output.append(line)
                if emit:
                    emit("execution_output", {"stream": "stderr", "text": line})
                continue
            if _PREFIX in line:
                before, marker = line.split(_PREFIX, 1)
                if before:
                    output.append(before)
                    if emit:
                        emit("execution_output", {"stream": "stdout", "text": before})
                try:
                    request = json.loads(marker.strip())
                    prompt = str(request.get("prompt", ""))
                    secret = bool(request.get("secret", False))
                except (ValueError, TypeError):
                    prompt, secret = "", False
                input_count += 1
                wait_started = time.monotonic()
                answer = broker.resolve(prompt, secret=secret, source="Python")
                task_deadline += time.monotonic() - wait_started
                if answer is None:
                    stdin = proc.stdin
                    if stdin is None:
                        raise RuntimeError("stdin pipe unavailable")
                    stdin.close()
                    _kill_tree(proc)
                    reason = ("no interactive user channel is available" if broker.ask is None
                              else "the input request was cancelled or unanswered")
                    output.append(f"\nINPUT REQUIRED ({reason}): {prompt}")
                    returncode = 125
                    break
                stdin = proc.stdin
                if stdin is None:
                    raise RuntimeError("stdin pipe unavailable")
                stdin.write((answer + "\n").encode("utf-8"))
                stdin.flush()
            else:
                output.append(line)
                if emit:
                    emit("execution_output", {"stream": "stdout", "text": line})
        else:
            returncode = proc.wait(timeout=1)
    except (BrokenPipeError, OSError) as exc:
        _kill_tree(proc)
        returncode = 125
        output.append(f"\nInput channel failed: {exc}")
    finally:
        if proc.poll() is None:
            _kill_tree(proc)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except Exception:
                pass
        for thread in threads:
            thread.join(timeout=1)
    if 'returncode' not in locals():
        returncode = proc.returncode if proc.returncode is not None else 1
    return InteractiveResult(returncode, "".join(output), input_count)
