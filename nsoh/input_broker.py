"""Live stdin broker for Python execution.

The child process emits a private line protocol for builtins.input(); ordinary
stdout/stderr remain separate and are drained concurrently to avoid pipe deadlocks.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable

_PREFIX = "__NSOH_INPUT_REQUEST__:"
_SECRET = re.compile(r"\b(password|passphrase|secret|api[_ -]?key|access[_ -]?token|credit.?card|cvv)\b", re.I)
_CONFIRM = re.compile(r"\b(confirm|are you sure|delete|remove|overwrite|format|drop table|proceed)\b", re.I)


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
            f"User task:\n{task[-5000:]}\n\nProgram (truncated):\n{code[:8000]}\n\n"
            f"Program input prompt:\n{prompt}\n\n"
            "Can this be answered safely and unambiguously from the supplied context?"
        )},
    ]
    try:
        result = llm.chat(messages, schema=schema, temperature=0.0, max_tokens=160,
                          purpose="input_broker")
        data = result.data if result and result.ok else None
        if data is None and result and result.ok:
            from .llm.client import extract_json
            data = extract_json(result.text)
        if isinstance(data, dict) and data.get("action") == "answer" and isinstance(data.get("value"), str):
            return data["value"]
    except Exception:
        pass
    return None


def run_interactive_python(code: str, cwd, timeout: int = 60, env: dict | None = None,
                           ask: Callable | None = None, llm=None, task: str = "",
                           emit: Callable | None = None) -> InteractiveResult:
    """Run Python while servicing builtins.input() in the same live process.

    Secrets and confirmation/destructive prompts are always user-only. If no
    human callback is available, unresolved prompts fail closed instead of
    silently supplying an invented value.
    """
    child_env = os.environ.copy()
    if env:
        child_env.update({str(k): str(v) for k, v in env.items()})
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", _bootstrap(code)],
            cwd=str(cwd), env=child_env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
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
                proc.kill()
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
                if emit:
                    emit("input_request", {"prompt": prompt, "request": input_count})
                answer = None
                # Never ask the model to handle credentials or approve risky actions.
                user_only = secret or bool(_SECRET.search(prompt) or _CONFIRM.search(prompt))
                if not user_only:
                    model_started = time.monotonic()
                    answer = _model_answer(llm, prompt, task, code)
                    task_deadline += time.monotonic() - model_started
                answer_source = "agent" if answer is not None else "user"
                if answer is None:
                    if ask is None:
                        proc.stdin.close()
                        proc.kill()
                        output.append(f"\nINPUT REQUIRED but no interactive user channel is available: {prompt}")
                        returncode = 125
                        break
                    try:
                        wait_started = time.monotonic()
                        answer = ask(prompt or "The running program needs input.", [])
                        task_deadline += time.monotonic() - wait_started
                    except Exception as exc:
                        proc.stdin.close()
                        proc.kill()
                        output.append(f"\nInput request failed: {type(exc).__name__}: {exc}")
                        returncode = 125
                        break
                # Empty strings are valid answers. None means the UI cancelled.
                if answer is None:
                    proc.stdin.close()
                    proc.kill()
                    output.append("\nExecution cancelled while waiting for input.")
                    returncode = 125
                    break
                proc.stdin.write((str(answer) + "\n").encode("utf-8"))
                proc.stdin.flush()
                if emit:
                    emit("input_response", {"request": input_count, "source": "user" if user_only else answer_source})
            else:
                output.append(line)
                if emit:
                    emit("execution_output", {"stream": "stdout", "text": line})
        else:
            returncode = proc.wait(timeout=1)
    except (BrokenPipeError, OSError) as exc:
        proc.kill()
        returncode = 125
        output.append(f"\nInput channel failed: {exc}")
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:
                pass
        for thread in threads:
            thread.join(timeout=1)
    if 'returncode' not in locals():
        returncode = proc.returncode if proc.returncode is not None else 1
    return InteractiveResult(returncode, "".join(output), input_count)
