"""Live performance metrics: tokens/s, TTFT, context usage, per-phase time, Ollama model state."""
from __future__ import annotations

import json
import statistics
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass
class CallStats:
    purpose: str = ""
    model: str = ""
    prompt_tokens: int | None = 0   # Ollama-reported prompt token count for this request (None = not reported)
    gen_tokens: int = 0
    load_s: float = 0.0
    prompt_s: float = 0.0
    gen_s: float = 0.0
    total_s: float = 0.0
    num_ctx: int = 0
    ok: bool = True

    @property
    def gen_tps(self) -> float:
        return self.gen_tokens / self.gen_s if self.gen_s > 0 else 0.0

    @property
    def prompt_tps(self) -> float:
        return (self.prompt_tokens or 0) / self.prompt_s if self.prompt_s > 0 and self.prompt_tokens else 0.0

    @property
    def ttft(self) -> float:
        return self.load_s + self.prompt_s

    @property
    def ctx_used(self) -> int:
        return (self.prompt_tokens or 0) + self.gen_tokens

    @property
    def prompt_known(self) -> bool:
        return self.prompt_tokens is not None

    @property
    def ctx_pct(self) -> float:
        return self.ctx_pct_for(self.num_ctx)

    def ctx_pct_for(self, window: int) -> float:
        return 100.0 * self.ctx_used / window if window > 0 else 0.0

    def line(self) -> str:
        return (f"{self.purpose or 'call'}: {self.total_s:.1f}s  ttft {self.ttft:.2f}s  "
                f"{self.gen_tps:.1f} tok/s gen  request ctx {fmt_k(self.ctx_used)}/{fmt_k(self.num_ctx)} ({self.ctx_pct:.0f}%, configured)")


def context_window(call: CallStats, state: dict | None) -> tuple[int, str]:
    """Prefer Ollama's active context size when it belongs to the model that made this call."""
    loaded_name = str((state or {}).get("name") or "")
    loaded_window = (state or {}).get("context_length")
    same_model = bool(call.model and loaded_name) and loaded_name.split(":")[0] == call.model.split(":")[0]
    if ((state or {}).get("loaded") and same_model and isinstance(loaded_window, int)
            and not isinstance(loaded_window, bool) and loaded_window > 0):
        return loaded_window, "Ollama loaded window"
    return call.num_ctx, "configured window"


def from_ollama(resp: dict, purpose: str, model: str, num_ctx: int) -> CallStats:
    ns = 1e-9
    g = lambda k: (resp.get(k) or 0)
    # A missing prompt count is UNKNOWN, not zero: zero would silently understate usage.
    prompt = resp.get("prompt_eval_count")
    prompt = prompt if isinstance(prompt, int) and not isinstance(prompt, bool) else None
    return CallStats(purpose, model, prompt, g("eval_count"), g("load_duration") * ns,
                     g("prompt_eval_duration") * ns, g("eval_duration") * ns, g("total_duration") * ns, num_ctx)


def fmt_k(n: float | None) -> str:
    if n is None:
        return "?"
    return f"{n / 1000:.1f}k" if n >= 1000 else f"{int(n)}"


def model_state(url: str, model: str, timeout: float = 2.0) -> dict:
    """What Ollama reports for the loaded model: VRAM residency (GPU offload %), context length, expiry."""
    try:
        d = json.loads(urllib.request.urlopen(url.rstrip("/") + "/api/ps", timeout=timeout).read())
    except Exception as e:
        return {"loaded": None, "error": str(e)[:80]}
    base = model.split(":")[0]
    for m in d.get("models", []):
        if m.get("name", "").split(":")[0] == base or m.get("model", "") == model:
            size, vram = m.get("size", 0) or 0, m.get("size_vram", 0) or 0
            return {"loaded": True, "name": m.get("name"), "size_gb": size / 1e9,
                    "gpu_pct": 100.0 * vram / size if size else 0.0, "context_length": m.get("context_length"),
                    "expires_at": m.get("expires_at")}
    return {"loaded": False}


class Telemetry:
    def __init__(self, listener=None):
        self.calls: list[CallStats] = []
        self.t0 = time.time()
        self.listener = listener
        self.phase: dict[str, float] = {}
        self.session = None

    def record(self, s: CallStats):
        self.calls.append(s)
        if self.session is not None:
            self.session.record_usage(s.prompt_tokens or 0, s.gen_tokens)
        if self.listener:
            self.listener(s)

    def bind_session(self, session):
        self.session = session

    @contextmanager
    def timed(self, name: str):
        t = time.time()
        try:
            yield
        finally:
            self.phase[name] = self.phase.get(name, 0.0) + time.time() - t

    def summary(self) -> dict:
        c = self.calls
        gen_s = sum(x.gen_s for x in c)
        out = {"calls": len(self.calls), "wall_s": time.time() - self.t0,
               "gen_tokens": sum(x.gen_tokens for x in c), "prompt_tokens": sum(x.prompt_tokens or 0 for x in c),
               "prompt_unknown": sum(1 for x in c if x.prompt_tokens is None),
               "avg_gen_tps": (sum(x.gen_tokens for x in c) / gen_s) if gen_s > 0 else 0.0,
               "peak_ctx_pct": max((x.ctx_pct for x in c), default=0.0),
               "last": c[-1] if c else None, "phase": dict(self.phase)}
        lat = sorted(x.total_s for x in c)
        out["p50_s"] = statistics.median(lat) if lat else 0.0
        out["p95_s"] = lat[min(len(lat) - 1, int(0.95 * len(lat)))] if lat else 0.0
        out["avg_ttft_s"] = (sum(x.ttft for x in c) / len(c)) if c else 0.0
        by: dict[str, list] = {}
        for x in c:
            by.setdefault(x.purpose or "call", []).append(x)
        out["by_purpose"] = {k: {"n": len(v), "gen_tokens": sum(i.gen_tokens for i in v),
                                 "secs": sum(i.total_s for i in v)} for k, v in by.items()}
        return out

    def render(self) -> str:
        s = self.summary()
        lines = ["── metrics ─────────────────────────────────────────",
                 f"model calls     {s['calls']}   wall {s['wall_s']:.1f}s",
                 f"generation      {s['gen_tokens']} tok   avg {s['avg_gen_tps']:.1f} tok/s",
                 f"prompt eval     {s['prompt_tokens']} tok"
                 + (f" (+{s['prompt_unknown']} call(s) with no reported count)" if s["prompt_unknown"] else "")
                 + f"   avg TTFT {s['avg_ttft_s']:.2f}s",
                 f"latency         p50 {s['p50_s']:.1f}s   p95 {s['p95_s']:.1f}s",
                 f"context         peak {s['peak_ctx_pct']:.0f}% of configured per-request window"]
        for k, v in sorted(s["by_purpose"].items(), key=lambda kv: -kv[1]["secs"]):
            lines.append(f"  {k:<10} {v['n']:>3} calls  {v['gen_tokens']:>6} tok  {v['secs']:.1f}s")
        if s["phase"]:
            lines.append("phases          " + "  ".join(f"{k} {v:.1f}s" for k, v in s["phase"].items()))
        return "\n".join(lines)

    def statusline(self, state: dict | None = None, color: bool = True) -> str:
        s = self.summary()
        last: CallStats | None = s["last"]
        c = (lambda code, t: f"\x1b[{code}m{t}\x1b[0m") if color else (lambda code, t: t)
        parts = []
        if state is not None:
            if state.get("loaded"):
                parts.append(c("32", "●") + f" {state.get('name', 'model')} {state.get('size_gb', 0):.1f}GB {state.get('gpu_pct', 0):.0f}%GPU")
            elif state.get("loaded") is False:
                parts.append(c("33", "○") + " model not loaded")
            else:
                parts.append(c("31", "✗") + " ollama unreachable")
        usage = getattr(self.session, "usage", None)
        if usage and usage.get("calls", 0):
            total = usage.get("prompt_tokens", 0) + usage.get("gen_tokens", 0)
            parts.append(f"ctx(session) {fmt_k(total)} tok")
        if last:
            window, _ = context_window(last, state)
            pct = last.ctx_pct_for(window)
            col = "32" if pct < 60 else ("33" if pct < 85 else "31")
            parts.append("last ctx " + c(col, f"{pct:.0f}%") + f" ({fmt_k(last.ctx_used)}/{fmt_k(window)})")
            parts.append(f"{last.gen_tps:.1f} tok/s")
            parts.append(f"ttft {last.ttft:.2f}s")
        parts.append(f"{s['calls']} calls · avg {s['avg_gen_tps']:.1f} tok/s · {s['gen_tokens']} tok")
        return " │ ".join(parts)
