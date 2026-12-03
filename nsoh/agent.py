"""AgentLoop: ReAct-style tool loop hardened for small models, a CONTINUING session (v0.4: evidence-preserving).

* The session (turns, reasoning graph, every step in full) persists across messages and restarts; every tool output is
  also stored immutably in the evidence store and addressable by id.
* PROMPTS ARE ASSEMBLED, NOT SLICED: sections with priorities shrink in explicit levels (apcm.fit_sections). Whatever is
  reduced is listed in a CONTEXT MANIFEST with the exact call that brings it back. The v0.3 blind `clip_mid` is gone.
* A deterministic controller outside the model (apcm.Sufficiency) shows an EVIDENCE STATUS, refuses edits to code the
  model never read, and asks for a test run before finishing an edit.
* Arguments are normalised by the ToolBook (aliases, Windows paths, `add()` -> `add`), calls are recorded, and what
  works on this repo is fed back as a TOOL PLAYBOOK. Decoding is constrained per tool (unknown tools/args cannot be emitted).
* Verified turns are distilled into reusable recipes (SkillLibrary).
* Loop detection is state-aware; the step budget is soft; one turn may batch up to `max_also` READ-ONLY calls.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from .apcm import ContextBudgetError, Policy, Section, Sufficiency, classify_task, fit_sections, manifest_block
from .llm.client import extract_json, validate
from .memory.manager import MemoryManager
from .prompting import GRAPH_SCHEMA, build_system, tool_schema
from .session import Session
from .skills import SkillLibrary
from .toolbook import ToolBook
from .tools.registry import Registry, ToolContext, ToolResult
from .util import clip, est_tokens

LONG_OUT = ("shell", "run_tests", "python_eval", "read_notebook")
RETRIEVAL_TOOLS = {
    "find_callers", "find_callees", "grep", "impact", "list_dir", "list_symbols",
    "overview", "reach", "read_file", "read_symbol", "read_notebook", "repo_map", "retrieve",
    "search_code", "spec_check",
}


def _notebook_selector_context(steps, session=None, max_cells: int = 40) -> tuple[str, str] | None:
    """Build a compact selector map from current and persisted notebook reads.

    Kept separate from generic retrieval clipping so cell identity and read
    provenance remain visible when ordinary step history is compacted.
    Persisted selectors are historical hints; the model must re-read before editing.
    """
    cells: dict[tuple[str, int], dict] = {}
    # Parse one cell at a time. The adapter emits SOURCE_END_TOKEN in the
    # header and guarantees that exact token is absent from source, so source
    # text containing fake cell markers cannot spoof this parser.
    cell_start_rx = re.compile(r"^========== CELL (\d+) BEGIN ==========$", re.MULTILINE)
    # Full-cell identity receipts persist across turns/restarts. They are
    # selectors only; the full source remains in the recorded read step.
    for ref in getattr(session, "notebook_refs", []) or []:
        if not isinstance(ref, dict):
            continue
        path = str(ref.get("path", "")).replace("\\", "/")
        if path.startswith("./"):
            path = path[2:]
        index = ref.get("index")
        if not path or isinstance(index, bool) or not isinstance(index, int) or index < 0:
            continue
        cell_id = ref.get("id")
        selector = ({"cell_id": cell_id}
                    if isinstance(cell_id, str) and cell_id
                    else {"cell_index": index})
        cells[(path, index)] = {
            "path": path,
            "index": index,
            "id": cell_id if isinstance(cell_id, str) and cell_id else "(none)",
            "selector": json.dumps(selector, ensure_ascii=False, separators=(",", ":")),
            "receipt": ref.get("receipt"),
            "cell_type": "unknown",
            "source_mode": "FULL_RECEIPT",
            "step": ref.get("step", 0),
        }

    for step in steps:
        tool = getattr(step, "tool", None)
        args = getattr(step, "args", {}) or {}
        path = str(args.get("path", "")).replace("\\", "/")
        if path.startswith("./"):
            path = path[2:]
        if tool == "edit_notebook_cell":
            if getattr(step, "ok", False):
                # A committed edit invalidates every previous receipt for this notebook.
                cells = {key: value for key, value in cells.items() if key[0] != path}
            elif "stale notebook cell" in str(getattr(step, "obs", "")).lower():
                # Rejected stale edits consume the specific receipt so the model
                # cannot keep attempting speculative rewrites with the old read.
                receipt = args.get("read_receipt")
                cells = {key: value for key, value in cells.items()
                         if value.get("receipt") != receipt}
            continue
        if not getattr(step, "ok", False) or tool != "read_notebook":
            continue
        output = getattr(step, "obs", "") or ""
        cursor = 0
        while (match := cell_start_rx.search(output, cursor)):
            index = int(match.group(1))
            header_start = match.end()
            source_begin = re.search(r"^SOURCE_BEGIN:\s*$", output[header_start:], re.MULTILINE)
            if source_begin is None:
                break
            header = output[header_start:header_start + source_begin.start()]
            token_match = re.search(r"^SOURCE_END_TOKEN: (.+)$", header, re.MULTILINE)
            if token_match is None:
                break
            end_token = token_match.group(1).strip()
            source_start = header_start + source_begin.end()
            token_pos = output.find(end_token, source_start)
            if token_pos < 0:
                break
            cell_end_marker = f"========== CELL {index} END =========="
            cell_end = output.find(cell_end_marker, token_pos + len(end_token))
            if cell_end < 0:
                break
            cursor = cell_end + len(cell_end_marker)

            body = header
            selector_match = re.search(r"^CELL_SELECTOR_JSON: (\{.*\})$", body, re.MULTILINE)
            if not selector_match:
                continue
            selector_text = selector_match.group(1).strip()
            try:
                selector = json.loads(selector_text)
            except (TypeError, ValueError):
                continue
            if not isinstance(selector, dict) or set(selector) not in ({"cell_id"}, {"cell_index"}):
                continue
            if "cell_index" in selector and selector["cell_index"] != index:
                continue
            cell_id_match = re.search(r"^CELL_ID: (.+)$", body, re.MULTILINE)
            receipt_match = re.search(r"^CELL_READ_RECEIPT: ([0-9a-f]{32})$", body, re.MULTILINE)
            type_match = re.search(r"^CELL_TYPE: (.+)$", body, re.MULTILINE)
            mode_match = re.search(r"^SOURCE_MODE: (FULL|PREVIEW)$", body, re.MULTILINE)
            cells[(path, index)] = {
                "path": path,
                "index": index,
                "id": cell_id_match.group(1).strip() if cell_id_match else "(none)",
                "selector": selector_text,
                "receipt": receipt_match.group(1) if receipt_match else None,
                "cell_type": type_match.group(1).strip() if type_match else "unknown",
                "source_mode": mode_match.group(1) if mode_match else "unknown",
                "step": getattr(step, "n", 0),
            }
    if not cells:
        return None

    entries = list(cells.values())[-max_cells:]
    header = (
        "# NOTEBOOK SELECTOR MAP\n"
        "Selectors below were extracted from structured reads and survive ordinary history clipping. "
        "For edits, use the CELL_READ_RECEIPT from the complete read; do not reconstruct expected_source from displayed text. "
        "FULL/FULL_RECEIPT means a complete read exists; if its receipt is missing, call read_notebook again. "
        "PREVIEW means call read_notebook again with the selector to fetch complete source.\n"
    )
    full_rows, compact_rows = [], []
    for item in entries:
        path_json = json.dumps(item["path"], ensure_ascii=False)
        receipt_text = f" CELL_READ_RECEIPT={item['receipt']}" if item.get("receipt") else ""
        full_rows.append(
            f"- path={path_json} CELL_INDEX={item['index']} CELL_ID={item['id']!r} "
            f"CELL_SELECTOR_JSON: {item['selector']}{receipt_text} CELL_TYPE={item['cell_type']} "
            f"SOURCE_MODE={item['source_mode']} read_step={item['step']}"
        )
        compact_rows.append(
            f"- path={path_json} CELL_INDEX={item['index']} CELL_SELECTOR_JSON: {item['selector']}"
            f"{receipt_text} SOURCE_MODE={item['source_mode']} read_step={item['step']}"
        )
    return header + "\n".join(full_rows), header + "\n".join(compact_rows)


def step_schema(names: list[str], max_also: int = 3) -> dict:
    """v0.3-compatible loose schema (kept for callers that only have tool names)."""
    call = {"type": "object", "required": ["tool"], "properties": {"tool": {"type": "string", "enum": names + ["final"]}, "args": {"type": "object"}}}
    props = {"thought": {"type": "string"},
             "graph": GRAPH_SCHEMA,
             "action": call}
    if max_also > 0:
        props["also"] = {"type": "array", "maxItems": max_also, "items": {"type": "object", "required": ["tool"], "properties": {"tool": {"type": "string", "enum": names}, "args": {"type": "object"}}}}
    return {"type": "object", "required": ["thought", "action"], "properties": props}


@dataclass
class Step:
    n: int
    thought: str
    tool: str
    args: dict
    ok: bool
    obs: str
    secs: float = 0.0
    stats: object = None
    turn: int = 0
    display: str | None = None       # untruncated output for the terminal
    streamed: bool = False           # output was already printed live
    batch: bool = False              # came from `also`
    cached: int = 0                  # nonzero: answered from the cached result of that earlier step
    ev: str = ""                     # evidence-store id of the COMPLETE output (never truncated)

    @property
    def summary(self) -> str:        # the model's compact view of older steps (prompt only); failures keep more of the error
        first = self.obs.strip().split("\n")[0]
        return first[:220] if not self.ok else first[:160]

    @property
    def text(self) -> str:           # what the human sees: everything
        return self.display if self.display is not None else self.obs


@dataclass
class AgentResult:
    final: str
    ok: bool
    steps: list = field(default_factory=list)
    patch: str = ""
    stopped: str = "final"


class AgentLoop:
    def __init__(self, ws, llm, registry: Registry, mem: MemoryManager, cfg, on_event=None, use_rag: bool = True,
                 session: Session | None = None, perms=None, ask_user=None, confirm_continue=None):
        self.ws, self.llm, self.reg, self.mem, self.cfg = ws, llm, registry, mem, cfg
        self.on_event = on_event or (lambda kind, data: None)
        self.use_rag, self.cancelled = use_rag, False
        self.session = session or Session()
        self.perms, self.ask_user, self.confirm_continue = perms, ask_user, confirm_continue
        self.names = registry.names()
        self.strict = bool(getattr(cfg, "strict_schema", True))
        self.schema = tool_schema(registry, cfg.max_also, self.strict)
        self.book: ToolBook = getattr(ws, "toolbook", None) or ToolBook()
        self.skills = SkillLibrary(cfg.state_dir / "skills.json") if getattr(cfg, "use_skills", True) else None
        self.policy = classify_task("")
        self.suff = Sufficiency(self.policy)
        self.state_v = 0

    @property
    def got(self):
        return self.session.got

    # ------------------------------------------------------------------ prompt
    def _system(self, task: str = "") -> str:
        rules = list(self.ws.con.invariants) + list(self.ws.con.notes)
        mode = self.perms.mode if self.perms is not None else "ask"
        return build_system(self.reg, mode, rules, self.policy if task else None, self.book, self.cfg.num_ctx)

    @staticmethod
    def _view(s: Step, limit: int) -> str:
        o = s.obs
        if len(o) <= limit:
            return o
        if s.tool in LONG_OUT:                                   # errors/summaries live at the END of command output
            h = int(limit * 0.35)
            return f"{o[:h]}\n…[{len(o) - limit} chars omitted from your view; full text: recall_step(n={s.n})]…\n{o[-(limit - h):]}"
        return f"{o[:limit]}…[+{len(o) - limit} chars not shown; full text: recall_step(n={s.n})]"

    def _history(self, steps: list[Step], full_last: int, keep: int, view: int = 1400) -> str:
        out = []
        if len(steps) > keep:
            out.append(f"[{len(steps) - keep} earlier step(s) this turn omitted; recall_step(n) reads any of them in full]")
            steps = steps[-keep:]
        for i, s in enumerate(steps):
            tag = f" [cached from step {s.cached}]" if s.cached else ""
            if view <= 0:
                out.append(f"… step {s.n}: {s.tool} {'ok' if s.ok else 'FAILED'}{tag}; full: recall_step(n={s.n})")
                continue
            head = f"step {s.n}: {s.tool}({clip(json.dumps(s.args, ensure_ascii=False), 140)}) {'ok' if s.ok else 'FAILED'}{tag}"
            out.append(head + ("\n" + self._view(s, view) if i >= len(steps) - full_last else
                              f" -> {s.summary}" + (f"  [full: recall_step({s.n})]" if len(s.obs) > len(s.summary) + 40 else "")))
        return "\n".join(out)

    def _retrieval_memory(self, steps: list[Step]) -> str:
        """Keep a compact index of successful exploration results visible as the detailed history shrinks."""
        rows, seen = [], set()
        for s in steps:
            if s.cached or not s.ok or s.tool not in RETRIEVAL_TOOLS:
                continue
            args = json.dumps(s.args, ensure_ascii=False, sort_keys=True, default=str)
            key = (s.tool, args)
            if key in seen:
                continue
            seen.add(key)
            result = " ".join(s.obs.split())
            # Keep notebook cell identity/selectors visible when older reads move
            # from full history into the compact retrieval receipt.
            limit = 1200 if s.tool == "read_notebook" else (
                180 if s.tool in ("read_file", "read_symbol") else 260
            )
            result = clip(result, limit)
            freshness = self.ws.evidence.status(s.ev, self.ws.index) if s.ev else "UNVERIFIED"
            source_note = "" if freshness == "CURRENT" else f" [source evidence {freshness}; historical only, re-read before relying]"
            rows.append(f"- step {s.n} {s.tool}({clip(args, 150)}): {result}{source_note} [full result: recall_step(n={s.n})]")
        if not rows:
            return ""
        return ("# GATHERED EVIDENCE INDEX\n"
                "Exploration results stay available here even when older history is summarized. "
                "Only CURRENT source evidence grounds present-state decisions; other states are historical/unverified. "
                "Check this index before repeating a read/search. If details are omitted, use the listed "
                "recall_step(n=...) instead of rerunning the same request.\n" + "\n".join(rows))

    def _sections(self, task, editor, cards, steps, n, max_steps, note) -> list[Section]:
        sess, got = self.session, self.got
        S: list[Section] = []
        S.append(Section("conversation", [sess.conversation_block(m) for m in (1400, 900, 400)] + [""], 4,
                         labels=["", "earlier turns shortened (recall_step n for detail)", "earlier turns heavily shortened (recall_step n)",
                                 "earlier turns not shown (recall_step n)"]))
        if cards:
            S.append(Section("cards", ["# RETRIEVED CARDS (structured RAG)\n" + clip(cards, m) for m in (2400, 1000)] + [""], 3,
                             labels=["", "retrieval cards shortened (use retrieve for more)", "retrieval cards not shown (use retrieve / search_code)"]))
        sym = self.ws.book.block(task, 900)
        S.append(Section("symbols", [sym, self.ws.book.block(task, 350), ""], 2, labels=["", "symbol hints shortened (list_symbols)", "symbol hints not shown (list_symbols)"]))
        S.append(Section("playbook", [self.book.block(m) for m in (900, 450)] + [""], 3,
                         labels=["", "tool playbook shortened (tool_help tool)", "tool playbook not shown (tool_help tool)"]))
        if self.skills is not None:
            S.append(Section("recipes", [self.skills.block(task, self.policy.name, 600), ""], 2, labels=["", "proven recipes not shown"]))
        S.append(Section("task", [f"# TASK\n{task}"], 10, essential=True))
        if editor:
            S.append(Section("editor", [f"# EDITOR CONTEXT\n{clip(editor, m)}" for m in (3000, 1500, 700, 400)], 6,
                             labels=["", "editor context shortened", "editor context shortened", "editor context cut to its first 400 chars"]))
        S.append(Section("status", [self.suff.block(), self.suff.compact_block()], 8, essential=True,
                         labels=["", "compact evidence status; detailed status omitted"]))
        notebook_selectors = _notebook_selector_context(steps, sess)
        if notebook_selectors:
            S.append(Section(
                "notebook_selectors",
                [notebook_selectors[0], notebook_selectors[1]],
                10,
                essential=True,
                labels=["", "compact selector map; use recall_step(n=...) for complete cell source"],
            ))
        gathered = self._retrieval_memory(steps)
        if gathered:
            S.append(Section("gathered", [gathered, clip(gathered, 1800), ""], 9,
                             labels=["", "some retrieval receipts omitted; use recall_step(n=...) for details",
                                     "retrieval receipts not shown; use recall_step(n=...)"]))
        if steps:
            lv = [(2, 14, 1400), (2, 9, 1400), (1, 6, 1200), (1, 4, 900), (1, 3, 600), (0, 2, 300)]
            # The manifest is the last-resort recovery path when APCM removes history.
            # Give the model executable, concrete selectors rather than the ambiguous
            # prose "recall_step n"; preserve the omitted-content marker as well.
            recall_refs = ", ".join(f"recall_step(n={s.n})" for s in steps)
            history_recovery = f"… history compacted; full step output: {recall_refs}"
            latest_recovery = f"… latest full tool output: recall_step(n={steps[-1].n})"
            history_variants = [
                "# HISTORY (this turn)\n" + self._history(steps, f, k, v) + "\n" + latest_recovery
                for f, k, v in lv
            ]
            history_variants.append("# HISTORY (compact)\n" + self._history(steps, 0, 2, 0) + "\n" + latest_recovery)
            history_labels = ["", f"older steps summarized; {history_recovery}",
                              f"older steps summarized; {history_recovery}",
                              f"only newest steps shown in full; {history_recovery}",
                              f"only newest steps shown in full; {history_recovery}",
                              f"one-line summaries only; {history_recovery}",
                              f"compact step selectors; {history_recovery}"]
            # Preserve at least the compact recent-step receipt. A tool result without
            # its corresponding observation is an incomplete context handoff.
            S.append(Section("history", history_variants, 10, essential=True, labels=history_labels))
        focus = got.focus()
        q = task + " " + (focus.text if focus else "")
        S.append(Section("memory", [self.mem.block(q, max_chars=m) for m in (2400, 900)] + [""], 5,
                         labels=["", "memory notes/facts shortened (recall tool)", "memory notes/facts not shown (recall tool)"]))
        S.append(Section("graph", ["# REASONING GRAPH\n" + got.render(m) for m in (1500, 700, 300)], 6,
                         labels=["", "reasoning graph shortened (/graph shows all)", "reasoning graph reduced to its focus"]))
        return S

    ORDER = ["conversation", "cards", "symbols", "playbook", "recipes", "task", "editor", "notebook_selectors", "status", "gathered", "history", "memory", "graph"]

    def _fit(self, system, task, editor, cards, steps, n, max_steps, note) -> str:
        """Fit both prompt messages under the estimated context limit or fail before calling the model."""
        footer = (f"# NOTE\n{note}\n\n" if note else "") + f"Step {n} of {max_steps}. Reply with the JSON object."
        available = self.cfg.num_ctx - self.cfg.gen_reserve
        sections = self._sections(task, editor, cards, steps, n, max_steps, note)
        base_tokens = est_tokens(system)
        footer_tokens = est_tokens(footer)
        budget = available - est_tokens(system + "\n\n" + footer) - 2
        if budget <= 0:
            raise ContextBudgetError(
                "mandatory context cannot fit: no prompt budget remains "
                f"(available={available}, system≈{base_tokens}, footer≈{footer_tokens}, note_chars={len(note)})"
            )
        for _ in range(32):
            text, notes = fit_sections(sections, budget, self.ORDER)
            man = manifest_block(notes, budget_tokens=max(0, budget - est_tokens(text)))
            user = "\n\n".join(x for x in (text, man, footer) if x)
            if est_tokens(system + "\n\n" + user) <= available:
                self._last_manifest = notes
                return user
            budget -= 1
        raise ContextBudgetError("mandatory context cannot fit after accounting for the complete system and user prompts")

    def _gate(self, tool: str, args: dict) -> str:
        """APCM read-before-edit: an edit that quotes code the model never saw is a guess; refuse it with the fix."""
        if not self.cfg.require_read_before_edit or tool not in ("edit", "write_file"):
            return ""
        if self.perms is not None and self.perms.mode == "plan":
            return ""
        root = self.ws.sb.path
        if tool == "edit":
            files = [str(e.get("file", "")).strip().replace("\\", "/").lstrip("./") for e in (args.get("edits") or []) if isinstance(e, dict)]
        else:
            files = [str(args.get("path", "")).strip().replace("\\", "/").lstrip("./")]
        files = [f for f in dict.fromkeys(files) if f and (root / f).is_file()]
        un = self.suff.unread(files)
        if not un:
            return ""
        return (f"READ FIRST: you have not read {', '.join(un)} in this session, so the text you want to replace would be a guess. "
                f"Call read_symbol(symbol=<the function/class you will change>) or read_file(path=\"{un[0]}\", start=1, end=120), "
                f"then repeat the edit with `search` copied exactly from that result.")

    # ------------------------------------------------------------------ run
    def run(self, task: str, max_steps: int | None = None, editor: str = "") -> AgentResult:
        cfg, sess, emit = self.cfg, self.session, self.on_event
        limit = max_steps or cfg.max_steps
        got = sess.graph(task)
        got.new_turn(task, sess.step_no)
        turn = sess.begin_turn(task)
        t_start, commits_before = time.time(), len(self.ws.commits)
        self.mem.ledger.invalidate(self.ws.index, self.ws.graph)
        ctx = ToolContext(self.ws, self.mem, cfg, self.llm, got, self.perms, sess, self.ask_user, emit)
        self.policy = classify_task(task)
        if self.perms is not None and self.perms.mode == "plan":
            self.policy = Policy(self.policy.name + "+plan", True, ("map", "read"),
                                 "Read-only planning: inspect the target and return an actionable plan without changing files.")
        self.suff = Sufficiency(self.policy)
        self.suff.seed(editor)                                    # attached/active files were shown to the model in full
        emit("task_plan", {"task": task, "items": self.suff.plan()})
        system = self._system(task)
        steps: list[Step] = []
        cards = ""

        def finish(answer: str, ok: bool, stopped: str) -> AgentResult:
            sess.end_turn(answer, stopped, time.time() - t_start, list(self.ws.commits[commits_before:]))
            self.mem.ledger.save()
            self.book.save()
            if self.skills is not None and ok and stopped == "final":
                try:
                    sk = self.skills.distill(task, self.policy.name, [{"tool": x.tool, "args": x.args, "ok": x.ok} for x in steps if not x.cached],
                                             len(self.ws.commits) > commits_before, ok)
                    if sk:
                        emit("skill", {"recipe": sk["recipe"], "wins": sk["wins"]})
                except Exception:
                    pass
            return AgentResult(answer, ok, steps, self.ws.patch() if (self.ws.commits or not ok) else "", stopped)

        if self.use_rag:
            try:
                emit("planning", {})
                plan = self.ws.srag.plan(self.llm, task)
                cards, _ = self.ws.srag.execute(plan, 1100)
                emit("plan", {"plan": plan, "cards": cards})
            except KeyboardInterrupt:
                emit("interrupted", {})
                return finish("Interrupted by you before the agent started.", False, "interrupted")
        seen: dict[tuple, tuple] = {}
        repeats = invalid = unreachable = turn_i = 0
        temp, note = 0.2, ""
        try:
            while True:
                if self.cancelled:
                    return finish("cancelled", False, "cancelled")
                if turn_i >= limit:
                    extra = self.confirm_continue(turn_i) if self.confirm_continue else 0
                    if extra and extra > 0:
                        limit += extra
                        continue
                    return finish("Reached the step limit without finishing. Everything so far is kept: ask me to continue.", False, "max-steps")
                turn_i += 1
                try:
                    user = self._fit(system, task, editor, cards, steps, turn_i, limit, note)
                except ContextBudgetError as exc:
                    emit("context_error", {"error": str(exc)})
                    return finish(f"Cannot proceed safely: {exc}", False, "context-overflow")
                msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
                emit("thinking", {"turn": turn_i, "limit": limit, "prompt_tokens": est_tokens(system) + est_tokens(user)})
                if self._last_manifest and turn_i == 1 or (self._last_manifest and self._last_manifest != getattr(self, "_shown_manifest", None)):
                    emit("context", {"notes": self._last_manifest})
                    self._shown_manifest = list(self._last_manifest)
                res = self.llm.chat(msgs, schema=self.schema, temperature=temp, purpose="agent",
                                    on_token=lambda t: emit("token", {"text": t}))
                if res.ok:
                    try:
                        if res.data is None:
                            if not isinstance(res.text, str):
                                raise ValueError("response text must be a string")
                            res.data = extract_json(res.text)
                        errors = validate(res.data, self.schema)
                    except (ValueError, RecursionError) as exc:
                        res.ok, res.error = False, f"invalid model response: {exc}"
                    else:
                        if errors:
                            res.ok, res.error = False, "agent response failed schema validation: " + "; ".join(errors[:3])
                if not res.ok:
                    turn_i -= 1                                   # a bad reply does not eat the step budget
                    if self.strict and res.error.startswith("ollama:") and ("HTTP Error 4" in res.error or "HTTP Error 5" in res.error):
                        # the server rejected the per-tool schema (older Ollama / llama.cpp grammar limits): degrade, do not die
                        self.strict, self.schema = False, tool_schema(self.reg, cfg.max_also, False)
                        emit("schema_fallback", {"error": res.error})
                        continue
                    if res.error.startswith("ollama:"):
                        unreachable += 1
                        if unreachable >= 2:
                            return finish(f"The model server is unreachable ({res.error}). Is Ollama running?", False, "model-unreachable")
                    else:
                        invalid += 1
                    # Formatting/schema failures are not improved by injecting sampling randomness.
                    # Keep the agent's low deterministic temperature and provide actionable diagnostics.
                    temp = 0.2
                    detail = res.error[:500]
                    note = (
                        "RESPONSE RECOVERY: Your previous response was rejected by the harness. "
                        f"Failure: {detail}. Return a fresh complete response matching the system JSON contract. "
                        "Do not continue the previous response, emit prose, markdown fences, or code. "
                        "Required top-level keys are thought and action; graph and also are optional."
                    )
                    raw = res.text if isinstance(res.text, str) else ""
                    emit("invalid", {
                        "n": turn_i + 1, "error": res.error, "count": invalid,
                        "raw_response": raw[:4000], "raw_truncated": len(raw) > 4000,
                        "response_meta": getattr(res, "response_meta", {}) or {},
                        "temperature": temp,
                    })
                    if invalid >= cfg.invalid_limit:
                        return finish(f"The model could not produce valid actions ({invalid} invalid replies in a row).", False, "invalid-json")
                    continue
                invalid = unreachable = 0
                temp, note = 0.2, ""
                d = res.data
                thought = str(d.get("thought", ""))
                graph_errs = got.apply_ops(d.get("graph", []), sess.step_no)     # evidence may only cite EXECUTED steps
                if got.changes or graph_errs:
                    emit("graph", {"changes": list(got.changes), "errors": graph_errs})
                tool = d["action"]["tool"]
                args = d["action"].get("args") or {}
                if tool == "final":
                    ans = str(args.get("answer") or thought) if isinstance(args, dict) else thought
                    gate = (self.suff.finish_gate() if not (self.perms is not None and self.perms.mode == "plan") else "")
                    if gate:                                       # deterministic plan gate: never bypass missing work
                        note = gate
                        emit("gate", {"message": gate})
                        continue
                    emit("final", {"answer": ans})
                    return finish(ans, True, "final")
                calls = [(tool, args, False)] + [(str(c.get("tool")), c.get("args") or {}, True) for c in (d.get("also") or [])[:cfg.max_also]]
                skipped = []
                for idx, (tool, args, is_also) in enumerate(calls):
                    argument_error = ""
                    if not isinstance(args, dict):
                        argument_error, args = "tool arguments must be an object", {}
                    spec = self.reg.tools.get(tool)
                    if is_also and (spec is None or not spec.readonly or spec.local_only):
                        skipped.append(tool)
                        continue
                    try:
                        args, fixes = self.book.normalize(tool, args, spec, self.ws.sb.path)
                    except ValueError as exc:
                        argument_error, fixes = str(exc), []
                    n = sess.step_no + 1
                    emit("action", {"n": n, "tool": tool, "args": args, "also": is_also, "thought": thought if idx == 0 else ""})
                    t0 = time.time()
                    sig = (tool, json.dumps(args, sort_keys=True, default=str), self.state_v)
                    cached = 0
                    ev = ""
                    if sig in seen:
                        repeats += 1
                        k, p_ok, p_obs, p_disp = seen[sig]
                        if repeats >= cfg.loop_limit:
                            return finish(f"Stopped: {repeats} consecutive repeats of calls that changed nothing. The agent was going in circles; rephrase the task or give it a hint.", False, "loop")
                        r_ok = p_ok
                        # A duplicate is a cache hit, not an empty result. Replay the original
                        # observation to the model so repeating read_file/recall_step cannot
                        # hide the evidence behind another warning. The tool is never re-executed.
                        obs = (f"[DUPLICATE REQUEST #{repeats}] {tool} with these exact arguments "
                               f"already ran at step {k}; nothing has changed since. "
                               f"replaying its cached result (no tool rerun).\n"
                               f"{p_obs}")
                        disp, cached = p_disp, k
                        note = (f"DUPLICATE RECOVERY: {tool} with these exact arguments already ran at step {k}. "
                                "Its cached result is included in the latest tool observation above. Read and use "
                                "that result; do not call this same request again or retrieve the same step again. "
                                "Choose the next missing item, perform the required verification, or synthesize "
                                "the answer from the evidence already returned.")
                        streamed = False
                        emit("nudge", {"n": n, "repeats": repeats, "of": k, "replayed": True})
                    else:
                        repeats = 0
                        blocked = self._gate(tool, args)
                        if blocked:
                            r = ToolResult(False, blocked, mutated=False)
                            emit("gate", {"message": blocked})
                        elif argument_error:
                            r = ToolResult(False, f"invalid tool arguments: {argument_error}", mutated=False)
                        else:
                            r = self.reg.call(tool, args, ctx)
                        r_ok, obs, disp, streamed = r.ok, r.output, r.display, r.streamed
                        mutated = r.mutated if r.mutated is not None else bool(spec and not spec.readonly)
                        if mutated:
                            self.state_v += 1
                            self.mem.ledger.invalidate(self.ws.index, self.ws.graph)
                        sha = lambda files: {f: self.ws.index.files[f].sha for f in files if f in self.ws.index.files}
                        for text, files in r.facts:
                            self.mem.ledger.add(text, f"step {n} {tool}", sha(files))
                        for subj, verb, obj, files, *ids in r.relations:
                            self.mem.ledger.add(f"{subj} {verb} {obj}", f"step {n} {tool}", sha(files), "relation",
                                                {"a": ids[0][0], "b": ids[0][1]} if ids else None)
                        if not blocked:                            # a refusal is not a result: the same call may be right after reading
                            seen[sig] = (n, r_ok, obs, disp)
                        self.book.record(tool, args, r_ok, obs)
                        self.suff.note(tool, args, r_ok, obs, mutated=mutated)
                        emit("task_progress", {"items": self.suff.plan()})
                        try:                                       # the COMPLETE output, immutable, addressable by id
                            files = {f: sha1v for f, sha1v in sha([m for _, fs in r.facts for m in fs]).items()}
                            ev = self.ws.evidence.put("step", f"session {sess.id} step {n} {tool}", disp if disp is not None else obs, files)
                        except Exception:
                            ev = ""
                    if fixes:
                        obs = "[args fixed: " + "; ".join(fixes) + "]\n" + obs
                    if idx == 0 and graph_errs:
                        obs += "\n[graph] " + "; ".join(graph_errs[:3])
                    st = Step(n, thought if idx == 0 else "", tool, args, r_ok, obs, time.time() - t0, res.stats if idx == 0 else None,
                              turn["n"], disp, streamed, is_also, cached, ev)
                    steps.append(st)
                    sess.record_step(st)
                    emit("step", {"step": st})
                if skipped:
                    steps[-1].obs += f"\n[also] skipped {skipped}: only read-only calls can be batched with `also`." if steps else ""
        except KeyboardInterrupt:
            emit("interrupted", {})
            return finish("Interrupted by you. The session is saved; the work so far (graph, facts, steps) is kept.", False, "interrupted")
