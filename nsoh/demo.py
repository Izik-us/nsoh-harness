"""`nsoh demo`: the real REPL, agent loop, tools, sandbox and verifiers driven by a SCRIPTED model that streams like a
local LLM. Shows the terminal UI without Ollama. Timings in the demo are simulated (the banner says so)."""
from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import textwrap
import time
from pathlib import Path

from .llm.client import LLMResult, validate
from .utilities.config import HarnessConfig
from .utilities.telemetry import CallStats, Telemetry
from .utilities.util import est_tokens

FILES = {
    "pkg/__init__.py": "from .core import add, Calculator\n",
    "pkg/core.py": '''
        def add(a, b):
            """Add two numbers."""
            return a - b


        class Calculator:
            """Sums lists."""

            def total(self, xs):
                t = 0
                for x in xs:
                    t = add(t, x)
                return t

            def mean(self, xs):
                return self.total(xs) / len(xs)
    ''',
    "pkg/util.py": '''
        from .core import add


        def double(x):
            return add(x, x)
    ''',
    "tests/test_core.py": '''
        from pkg import add, Calculator


        def test_add():
            assert add(2, 3) == 5


        def test_total():
            assert Calculator().total([1, 2, 3]) == 6


        def test_mean():
            assert Calculator().mean([2, 4]) == 3
    ''',
}
T1 = "why does Calculator.total return the wrong sum? fix it and prove it"
T2 = "who else calls add()? check what you already learned before searching again"


def _act(thought, tool, args=None, graph=None, also=None):
    d = {"thought": thought, "graph": graph or [], "action": {"tool": tool, "args": args or {}}}
    if also:
        d["also"] = also
    return d


class DemoLLM:
    """Streams scripted replies token-by-token. Turn 2 builds its answer from the prompt, proving remembered
    relationships really reach the model."""

    def __init__(self, tel: Telemetry, delay: float = 0.006):
        self.tel, self.delay, self.model, self.num_ctx, self.telemetry = tel, delay, "demo-model (scripted)", 8192, tel
        self.seen: dict[str, int] = {}

    def embed(self, texts):
        return None

    def _script(self, task: str, prompt: str, i: int):
        if task.startswith("why does Calculator.total"):
            steps = [
                _act("total() just delegates to add(), so I will read add() before blaming total().", "search_code", {"query": "add two numbers"},
                     [{"op": "add", "kind": "hypothesis", "text": "add() subtracts instead of adding", "parent": "g1"}],
                     [{"tool": "find_callers", "args": {"symbol": "add"}}, {"tool": "find_callees", "args": {"symbol": "Calculator.total"}}]),
                _act("Reading add() settles it.", "read_symbol", {"symbol": "pkg/core.py::add"}),
                _act("`return a - b` is the bug, which supports the hypothesis. One-line fix.", "edit",
                     {"title": "fix add: return the sum", "edits": [{"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a + b"}]},
                     [{"op": "evidence", "id": "h1", "stance": "supports", "text": "add() returns a - b", "source": 2}]),
                _act("The edit verified; I will run the whole suite to be sure nothing else moved.", "run_tests", {"paths": ["tests"]}),
                _act("A last end-to-end probe with real numbers.", "shell", {"command": "python -c \"from pkg import Calculator; print(Calculator().total([1, 2, 3]))\""}),
                _act("", "final", {"answer": "Calculator.total was correct; the bug was in add(), which returned a - b. Fixed to a + b (verified: syntax, scope, lint, call graph, tests). total([1, 2, 3]) now prints 6."}),
            ]
            return steps[min(i, len(steps) - 1)]
        rel = re.findall(r"^- (\S+ uses \S+)", prompt.split("# LEARNED RELATIONSHIPS", 1)[-1].split("\n\n", 1)[0], re.M) if "# LEARNED RELATIONSHIPS" in prompt else []
        if i == 0:
            return _act("Earlier I learned who uses add(); I will re-read step 2 in full instead of searching again.", "recall_step", {"n": 2})
        about = "; ".join(rel[:4]) or "nothing remembered"
        return _act("", "final", {"answer": f"From what I learned earlier (no new search needed): {about}. add() itself is now fixed and verified."})

    def chat(self, messages, schema=None, temperature=0.2, seed=None, max_tokens=2048, purpose="", on_token=None) -> LLMResult:
        prompt = messages[-1]["content"]
        if schema and "queries" in schema.get("properties", {}):
            data = {"symbols": [s for s in ("Calculator.total",) if "total" in prompt], "queries": ["total sum add"] if "total" in prompt else ["add callers"], "expand": []}
        else:
            m = re.search(r"# TASK\n(.*?)\n\n", prompt, re.S)
            task = (m.group(1) if m else "").strip()
            i = self.seen.get(task, 0)
            self.seen[task] = i + 1
            data = self._script(task, prompt, i)
        text = json.dumps(data, ensure_ascii=False)
        for k in range(0, len(text), 4):
            if on_token:
                on_token(text[k:k + 4])
            if self.delay:
                time.sleep(self.delay)
        gen = max(1, est_tokens(text))
        ptoks = est_tokens(json.dumps(messages))
        stats = CallStats(purpose or "call", self.model, ptoks, gen, 0.0, ptoks / 38.0, gen / 4.2, ptoks / 38.0 + gen / 4.2, self.num_ctx)
        self.tel.record(stats)                                   # simulated CPU-class numbers (~4 tok/s)
        res = LLMResult(text=text, data=data, stats=stats)
        if schema:
            errs = validate(data, schema)
            if errs:
                res.ok, res.error = False, "; ".join(errs[:3])
        return res


def run_demo(fast: bool = False, color: bool | None = None, out=None, interactive_input=None):
    out = out or sys.stdout
    tmp = Path(tempfile.mkdtemp(prefix="nsoh-demo-"))
    for rel, body in FILES.items():
        p = tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body).lstrip("\n"))
    (tmp / ".nsoh").mkdir()
    cfg = HarnessConfig.load(tmp)
    tel = Telemetry()
    llm = DemoLLM(tel, 0.0 if fast else 0.006)
    from .core.repl import Repl
    lines = iter([T1, "y", "@pkg/util.py " + T2, "!ls pkg", "/diff", "/apply", "/mode plan", "/facts", "/sessions", "/quit"])
    holder = {}

    def inp(prompt=""):
        line = next(lines)
        plain = re.sub(r"[\x01\x02]", "", prompt)
        holder["repl"].ui.p(plain + line)
        return line
    repl = Repl(cfg, llm, tel, out=out, inp=inp, color=color)
    holder["repl"] = repl
    repl.ui.p(repl.c("33", "demo: scripted model, real harness. Model timings below are SIMULATED (~4 tok/s); everything else is the real code path."))
    try:
        repl.start(warm=False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
