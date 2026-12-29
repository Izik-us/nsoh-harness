"""Terminal UI: live spinner, streamed thoughts, full (untruncated) actions and results, reasoning-graph activity,
coloured diffs, permission prompts, banner. Stdlib only; degrades to plain deterministic text when not a TTY."""
from __future__ import annotations

import json
import random
import re
import shutil
import sys
import threading
import time
from contextlib import contextmanager

from ..utilities.permissions import rule_for
from ..utilities.textio import SafeOut

FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
VERBS = ["Pondering", "Reading the call graph", "Consulting the AST", "Cross-referencing symbols", "Sharpening the verifier",
         "Untangling imports", "Chasing a hypothesis", "Tracing callers", "Weighing the evidence", "Squinting at the diff",
         "Following the data flow", "Counting parameters", "Asking the type checker nicely", "Folding proteins (metaphorically)",
         "Walking the dependency graph", "Checking the invariants", "Reasoning about shapes", "Interrogating the index"]
TIPS = ["!git status runs any shell command in your repo — output streams live",
        "@path/to/file.py attaches a file to your message (@file.py:10-40 for a line range)",
        "/mode plan makes the agent read-only · /mode auto stops it asking before shell commands",
        "the agent remembers earlier messages — /resume opens a session picker; /new starts a fresh conversation",
        "Ctrl-C interrupts the agent without losing what it has learned so far",
        "/expand 12 prints the full stored output of step 12",
        "end a line with \\ to continue your message on the next line",
        "/allow shell(pytest) lets the agent run pytest in your real repo without asking",
        "/share writes this whole session to a markdown file",
        "Tab completes /commands and @files"]
DIFF_HEAD = ("diff --git", "index ", "+++ ", "--- ", "new file mode", "deleted file mode")
# C0 controls except tab/newline, DEL, the C1 range (8-bit CSI/OSC ...), and bidi/invisible format characters
_UNSAFE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def sanitize(text) -> str:
    """Strip terminal control characters from untrusted text (model output, tool arguments and output, file content).
    Escape sequences lose their ESC byte, so they print as inert text. Apply BEFORE adding the harness's own colours."""
    text = text if isinstance(text, str) else str(text)
    return _UNSAFE.sub("", text) if _UNSAFE.search(text) else text


def escape_visible(text: str) -> str:
    """Show every unusual character as a visible escape (\\r, \\x1b, \\u202e ...) instead of letting the terminal act on it."""
    out = []
    for ch in text:
        if ch == "\n" or (ch.isprintable() and not _UNSAFE.match(ch)):
            out.append(ch)
        else:
            out.append(repr(ch)[1:-1])
    return "".join(out)


UI_EVENT_SCHEMA = {
    "planning": {"optional": []},
    "task_plan": {"required": {"task": str, "items": list}},
    "task_progress": {"required": {"items": list}},
    "plan": {"required": {"plan": dict, "cards": str}},
    "thinking": {"required": {"turn": int, "limit": int}},
    "token": {"required": {"text": str}},
    "graph": {"required": {"changes": list, "errors": list}},
    "action": {"required": {"n": int, "tool": str, "args": dict, "also": bool}},
    "output": {"required": {"line": str}},
    "context": {"required": {"notes": list}},
    "gate": {"required": {"message": str}},
    "schema_fallback": {"required": {"error": str}},
    "skill": {"required": {"recipe": list, "wins": int}},
    "nudge": {"required": {"n": int, "repeats": int, "of": int}},
    "step": {"required": {"step": object}},
    "invalid": {"required": {"error": str}},
    "interrupted": {"optional": []},
    "context_error": {"required": {"error": str}},
    "final": {"required": {"answer": str}},
}


class ThoughtStreamer:
    """Pulls the `thought` string out of a JSON reply while it is still being generated."""
    KEY = re.compile(r'"thought"\s*:\s*"')

    def __init__(self):
        self.reset()

    def reset(self):
        self.buf, self.state, self.done = "", "seek", False

    def feed(self, piece: str) -> str:
        if self.state == "done":
            return ""
        self.buf += piece
        if self.state == "seek":
            m = self.KEY.search(self.buf)
            if not m:
                self.buf = self.buf[-40:]
                return ""
            self.buf, self.state = self.buf[m.end():], "in"
        out, buf, i = [], self.buf, 0
        while i < len(buf):
            ch = buf[i]
            if ch == '"':
                self.state, self.done, self.buf = "done", True, ""
                return "".join(out)
            if ch == "\\":
                if i + 1 >= len(buf):
                    break
                nx = buf[i + 1]
                if nx == "u":
                    if i + 6 > len(buf):
                        break
                    try:
                        out.append(chr(int(buf[i + 2:i + 6], 16)))
                    except ValueError:
                        pass
                    i += 6
                    continue
                out.append({"n": "\n", "t": " ", "r": "", "b": "", "f": ""}.get(nx, nx))
                i += 2
                continue
            out.append(ch)
            i += 1
        self.buf = buf[i:]
        return "".join(out)


def _dur(s: float) -> str:
    return f"{s:.0f}s" if s < 60 else f"{int(s // 60)}m{int(s % 60):02d}s"


def looks_like_diff(text: str) -> bool:
    return "\n@@ " in text or text.startswith("diff --git") or "\ndiff --git" in text


def _center(rows, w=15):
    return [r.strip().center(w) for r in rows]


# the NSOH spider: symbolic web of eight legs around a neural core (eyes are the two bright dots)
SPIDER = _center(["█▄       ▄█", "▀█▄ ▄▀▄ ▄█▀", "▀██●█●██▀", "▄▄███████████▄▄", "▀█████████▀", "▄█▀ ▀███▀ ▀█▄", "█▀   ▄▀ ▀▄   ▀█", "▀   ▀"])
SPIDER_COLORS = ["38;5;45", "38;5;45", "38;5;75", "38;5;75", "38;5;111", "38;5;141", "38;5;141", "38;5;177"]


class Ui:
    def __init__(self, out=None, color: bool = True, live: bool | None = None, width: int | None = None):
        self.out, self.color = SafeOut(out or sys.stdout), color
        self.live = live if live is not None else bool(hasattr(self.out, "isatty") and self.out.isatty())
        self._w = width
        self._lock = threading.RLock()
        self._spin: dict | None = None
        self._paused = False
        self._drawn = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._stream, self._streaming, self._streamed_thought = ThoughtStreamer(), False, False
        self.tokens, self.tok_t0 = 0, None

    # ------------------------------------------------------------------ primitives
    @property
    def width(self) -> int:
        return self._w or (shutil.get_terminal_size((100, 24)).columns if self.live else 100)

    def c(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def _clear(self):
        if self._drawn:
            self.out.write("\r\x1b[2K")
            self._drawn = False

    def w(self, text: str):
        with self._lock:
            self._clear()
            self.out.write(text)
            self.out.flush()

    def p(self, text: str = ""):
        self.w(text + "\n")

    def rl(self, s: str) -> str:
        """Mark ANSI codes zero-width for readline prompts."""
        return re.sub(r"(\x1b\[[0-9;]*m)", "\x01\\1\x02", s) if self.color else s

    # ------------------------------------------------------------------ spinner
    def spin(self, label: str):
        if not self.live:
            return
        with self._lock:
            self._spin = {"label": label, "t0": time.time()}
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def stop_spin(self):
        with self._lock:
            self._spin = None
            self._clear()
            self.out.flush()

    def _loop(self):
        i = 0
        while not self._stop.is_set():
            with self._lock:
                if self._spin and not self._paused:
                    el = time.time() - self._spin["t0"]
                    extra = ""
                    if self.tokens and self.tok_t0:
                        extra = f" · ↓ {self.tokens} tok · {self.tokens / max(0.001, time.time() - self.tok_t0):.1f} tok/s"
                    line = f"{FRAMES[i % len(FRAMES)]} {self._spin['label']} ({_dur(el)}{extra} · ctrl-c to interrupt)"
                    self.out.write("\r\x1b[2K" + self.c("36", line[:max(10, self.width - 2)]))
                    self.out.flush()
                    self._drawn = True
            i += 1
            time.sleep(0.09)

    @contextmanager
    def paused(self):
        with self._lock:
            was, self._paused = self._paused, True
            self._clear()
        try:
            yield
        finally:
            self._paused = was

    def close(self):
        self._stop.set()
        self.stop_spin()

    # ------------------------------------------------------------------ event rendering
    def on_event(self, kind: str, d: dict):
        spec = UI_EVENT_SCHEMA.get(kind)
        if spec is None:
            return
        if not isinstance(d, dict):
            self.p(self.c("33", f"    ! invalid UI event {kind}: payload must be an object"))
            return
        missing = [k for k, typ in spec.get("required", {}).items()
                   if k not in d or not isinstance(d[k], typ)]
        if missing:
            self.p(self.c("33", f"    ! invalid mandatory UI event {kind}: missing/invalid {', '.join(missing)}"))
            return
        fn = getattr(self, f"ev_{kind}", None)
        if fn:
            fn(d)

    def _end_thought(self):
        if self._streaming:
            self.w("\n")
            self._streaming = False
        self._paused = False

    def ev_planning(self, d):
        self.spin("Mapping the codebase")

    def ev_task_plan(self, d):
        self.stop_spin()
        self.p(self.c("36;1", "  ▸ EXECUTION PLAN / TODO"))
        for item in d["items"]:
            if not isinstance(item, dict):
                continue
            done = item.get("status") == "completed"
            required = item.get("required", False)
            mark = "✓" if done else ("○" if required else "·")
            label = sanitize(item.get("description", item.get("id", "task")))
            self.p(f"    {self.c('32' if done else '36' if required else '90', mark)} {label}")

    def ev_task_progress(self, d):
        items = [item for item in d["items"] if isinstance(item, dict)]
        required = [item for item in items if item.get("required")]
        done = sum(item.get("status") == "completed" for item in required)
        pending = [sanitize(item.get("id", "task")) for item in required if item.get("status") != "completed"]
        suffix = "all required steps complete" if not pending else "pending: " + ", ".join(pending)
        self.p(self.c("90", f"    TODO progress {done}/{len(required)} · {suffix}"))

    def ev_plan(self, d):
        self.stop_spin()
        pl = d["plan"]
        self.p(self.c("90", sanitize(f"  ⌕ retrieval plan · symbols {pl.get('symbols', [])} · queries {pl.get('queries', [])}" +
                               (f" · expand {pl['expand']}" if pl.get("expand") else ""))))

    def ev_thinking(self, d):
        self._stream.reset()
        self._streamed_thought, self._streaming = False, False
        self.tokens, self.tok_t0 = 0, None
        self.spin(f"{random.choice(VERBS)}… step {d.get('turn', '?')}/{d.get('limit', '?')}")

    def ev_token(self, d):
        if self.tok_t0 is None:
            self.tok_t0 = time.time()
        self.tokens += 1
        delta = sanitize(self._stream.feed(d["text"]))
        if delta:
            with self._lock:
                if not self._streaming:
                    self._paused, self._streaming = True, True
                    self.w("\n  " + self.c("35;1", "✻ "))
                self.w(self.c("2;3", delta.replace("\n", "\n    ")))
        if self._stream.done and self._streaming:
            self._end_thought()
            self._streamed_thought = True

    def timing(self, s):
        self.p(self.c("90", f"      ⏱ {s.line()}"))

    def ev_graph(self, d):
        self._end_thought()
        self.stop_spin()
        for ch in d.get("changes", []):
            k = ch[0]
            if k == "add":
                n = ch[1]
                if n.kind == "evidence":
                    continue
                sym = {"hypothesis": ("35", "◇"), "subgoal": ("34", "▸"), "action": ("90", "·")}.get(n.kind, ("90", "·"))
                self.p(f"    {self.c(sym[0], sym[1])} {self.c(sym[0], n.kind)} {self.c('1', sanitize(n.id))}  {sanitize(n.text)}")
            elif k == "merge":
                self.p(self.c("90", f"    ≈ merged into {ch[1].id} (near-duplicate)"))
            elif k == "evidence":
                _, h, stance, e, src = ch
                sup = stance == "supports"
                self.p(f"    {self.c('32' if sup else '31', '＋' if sup else '－')} {self.c('1', h.id)} {stance} "
                       f"{self.c('90', f'(step {src}, now {h.score:.2f})')}  {sanitize(e.text)}")
            elif k == "status":
                n = ch[1]
                col, sym = {"supported": ("32", "✔"), "done": ("32", "✔"), "refuted": ("31", "✕")}.get(n.status, ("90", "·"))
                self.p(f"    {self.c(col, sym)} {self.c('1', n.id)} {self.c(col, n.status)}")
        for e in d.get("errors", []):
            self.p(self.c("33", f"    ! graph: {sanitize(e)}"))

    @staticmethod
    def _block(label: str, text: str, ind: str = "        ") -> list[str]:
        return [f"{ind}┆ {label}"] + [f"{ind}┆ {ln}" for ln in text.split("\n")]

    def fmt_args(self, tool: str, args: dict) -> tuple[str, list[str]]:
        inline, blocks = [], []
        for k, v in args.items():
            k = sanitize(k)
            if k == "edits" and isinstance(v, list) and all(isinstance(e, dict) for e in v):
                for i, e in enumerate(v, 1):
                    blocks.append(self.c("1", f"        ┆ edit {i}: {sanitize(e.get('file', '?'))}"))
                    blocks += [self.c("31", f"        ┆ - {ln}") for ln in sanitize(e.get("search", "")).split("\n")]
                    blocks += [self.c("32", f"        ┆ + {ln}") for ln in sanitize(e.get("replace", "")).split("\n")]
                inline.append(f"{len(v)} edit(s)")
            elif isinstance(v, str) and ("\n" in v or len(v) > 90):
                blocks += [self.c("90", ln) for ln in self._block(k, sanitize(v))]
                inline.append(f"{k}=…")
            elif isinstance(v, (list, dict)) and len(json.dumps(v, ensure_ascii=False)) > 100:
                blocks += [self.c("90", ln) for ln in self._block(k, sanitize(json.dumps(v, ensure_ascii=False, indent=2)))]
                inline.append(f"{k}=…")
            else:
                inline.append(sanitize(f"{k}={json.dumps(v, ensure_ascii=False)}"))
        return ", ".join(inline), blocks

    def ev_action(self, d):
        self._end_thought()
        self.stop_spin()
        if d.get("thought") and not self._streamed_thought:
            self.p("\n  " + self.c("35;1", "✻ ") + self.c("2;3", sanitize(d["thought"])))
        inline, blocks = self.fmt_args(d["tool"], d["args"])
        lead = self.c("90", "  ┊ ") if d.get("also") else "\n  "
        self.p(f"{lead}{self.c('36;1', '●')} {self.c('1', sanitize(d['tool']))}({inline})" + (self.c("90", "  [batched]") if d.get("also") else ""))
        for b in blocks:
            self.p(b)
        self.spin(f"Running {sanitize(d['tool'])}")

    def ev_output(self, d):
        self.p("      " + self.c("90", "│ ") + sanitize(d["line"]))

    def ev_context(self, d):
        self.p(self.c("90", "      ◌ context fitted to the window: " + sanitize("; ".join(map(str, d.get("notes", [])[:4])))))

    def ev_gate(self, d):
        self.p(self.c("33", "      ⛨ " + sanitize(d.get("message", ""))[:240]))

    def ev_schema_fallback(self, d):
        self.p(self.c("33", "      ⚠ the server rejected the per-tool decoding schema; falling back to the loose schema for this session "
                            f"({sanitize(d.get('error', ''))[:80]})"))

    def ev_skill(self, d):
        self.p(self.c("32", f"      ✎ learned a recipe ({d.get('wins', 1)}×): " + sanitize(" → ".join(map(str, d.get("recipe", []))))[:200]))

    def ev_nudge(self, d):
        self.p(self.c("33", f"      ↻ same call as step {d['of']}, nothing changed since — answering from cache (repeat #{d['repeats']})"))

    def _color_result(self, text: str) -> list[str]:
        diff = looks_like_diff(text)
        out = []
        for ln in text.split("\n"):
            if diff and ln.startswith("+") and not ln.startswith("+++"):
                out.append(self.c("32", ln))
            elif diff and ln.startswith("-") and not ln.startswith("---"):
                out.append(self.c("31", ln))
            elif diff and ln.startswith("@@"):
                out.append(self.c("36", ln))
            elif diff and ln.startswith(DIFF_HEAD):
                out.append(self.c("1;90", ln))
            elif ln.startswith("VERIFIED"):
                out.append(self.c("32;1", "✦ " + ln))
            elif ln.startswith(("REJECTED", "NOT RUN")):
                out.append(self.c("31;1", "✘ " + ln))
            else:
                out.append(ln)
        return out

    def ev_step(self, d):
        self.stop_spin()
        s = d["step"]
        mark = self.c("32", "✓") if s.ok else self.c("31", "✗")
        tag = self.c("90", f" ↻ cached from step {s.cached}") if s.cached else ""
        text = sanitize(s.text)
        if s.streamed:                                   # the command's output already streamed live; show status + harness notes
            lines = text.split("\n")
            self.p(f"      {self.c('90', '⎿')} {mark} {lines[0]}")
            i = next((k for k, ln in enumerate(lines) if ln.startswith(("[sandbox]", "[repo]"))), None)
            for ln in (self._color_result("\n".join(lines[i:])) if i is not None else []):
                self.p("        " + ln)
            return
        self.p(f"      {self.c('90', '⎿')} {mark} {self.c('90', f'{s.secs:.1f}s')}{tag}")
        for ln in self._color_result(text):
            self.p("        " + ln)

    def ev_invalid(self, d):
        self._end_thought()
        self.stop_spin()
        self.p(self.c("33", f"  ! the model's reply was not valid ({sanitize(d['error'])}); resampling ({d.get('count', 1)})"))

    def ev_interrupted(self, d):
        self._end_thought()
        self.stop_spin()
        self.p(self.c("33", "\n  ⏹ interrupted — your session is saved"))

    # ------------------------------------------------------------------ chrome
    def hr(self, ch: str = "─"):
        self.p(self.c("90", ch * min(self.width, 100)))

    def answer(self, text: str, ok: bool, stopped: str, steps: int, secs: float, tokens: int | None = None):
        self.stop_spin()
        head = (self.c("32;1", "✔ done") if ok else self.c("33;1", f"■ stopped: {sanitize(stopped)}"))
        meta = f"{steps} step{'s' if steps != 1 else ''} · {_dur(secs)}" + (f" · {tokens} tok" if tokens else "")
        self.p()
        self.p(f"  {head}  {self.c('90', meta)}")
        for ln in sanitize(text or "(no answer)").split("\n"):
            self.p(f"  {self.c('90', '│')} {ln}")

    def banner(self, version: str, model: str, window: int, pack: int, repo: str, files, symbols, ntools: int, mode: str, session: str, mem: dict):
        info = [None,
                f"{self.c('1', 'NSOH ' + version)} · neuro-symbolic agent harness",
                f"{model} · window {window} · pack {pack} tok",
                f"{repo} · {files} files · {symbols} symbols · {ntools} tools",
                self.c("90", f"mode {mode} · session {session}"),
                self.c("90", f"memory: {mem.get('working_facts', 0)} facts, {mem.get('relations', 0)} relations, {mem.get('notes', 0)} notes"),
                self.c("90", f"tip: {random.choice(TIPS)}"), None]
        for i, row in enumerate(SPIDER):
            art = row.replace("●", self.c("38;5;203;1", "●") + "\x1b[0m" if self.color else "●") if i == 2 else row
            body = self.c(SPIDER_COLORS[i], art) if i != 2 else self.c(SPIDER_COLORS[i], row).replace("●", self.c("38;5;203;1", "●") + (f"\x1b[{SPIDER_COLORS[i]}m" if self.color else ""))
            self.p(f"  {body}   {info[i] or ''}".rstrip())

    # ------------------------------------------------------------------ interactive prompts
    def permission(self, kind: str, cmd: str, where: str, inp) -> str:
        rule = rule_for(kind, cmd)                       # exactly the rule that [a] / [N] will store
        where_txt = "in your REAL repo" if where == "repo" else "in the sandbox copy"
        with self.paused():
            self.p()
            self.p(self.c("33", "  ╭─ permission ────────────────────────────────────────"))
            self.p(self.c("33", "  │ ") + self.c("1", f"⚠ the agent wants to run a {kind} command {where_txt}:"))
            for ln in cmd.split("\n"):                    # escaped: \r, ESC ... are shown, never acted on
                self.p(self.c("33", "  │   ") + self.c("1", escape_visible(ln)))
            shown = escape_visible(rule)
            self.p(self.c("33", "  ╰─ ") + f"[y] once  [a] always allow {shown}  [A] allow everything  [n] no  [N] never: {shown}")
            try:
                ans = inp(self.rl(self.c("33;1", "  allow? ❯ "))).strip()
            except EOFError:
                ans = "n"                   # Ctrl-C is NOT swallowed: it propagates and cancels the agent's turn
        return ans if ans in ("y", "a", "A", "n", "N") else ("y" if ans.lower() == "yes" else "n")

    def question(self, q: str, options: list[str], inp) -> str:
        with self.paused():
            self.p()
            self.p(self.c("35", "  ╭─ the agent asks ────────────────────────────────────"))
            self.p(self.c("35", "  │ ") + self.c("1", sanitize(q)))
            for i, o in enumerate(options, 1):
                self.p(self.c("35", "  │ ") + f"{i}. {sanitize(o)}")
            self.p(self.c("35", "  ╰─ ") + ("pick a number or type an answer" if options else "type your answer"))
            try:
                ans = inp(self.rl(self.c("35;1", "  answer ❯ "))).strip()
            except EOFError:
                return ""                   # Ctrl-C propagates and cancels the agent's turn
        if ans.isdigit() and 1 <= int(ans) <= len(options):
            return options[int(ans) - 1]
        return ans

    def keep_going(self, steps: int, extend: int, inp) -> int:
        with self.paused():
            self.p()
            self.p(self.c("33", f"  ⏸ {steps} steps used and the task is not finished."))
            try:
                ans = inp(self.rl(self.c("33;1", f"  keep going? [Enter = +{extend} steps · a number · n = stop] ❯ "))).strip().lower()
            except (EOFError, KeyboardInterrupt):
                return 0
        if ans in ("n", "no", "stop", "q"):
            return 0
        return int(ans) if ans.isdigit() and int(ans) > 0 else extend
