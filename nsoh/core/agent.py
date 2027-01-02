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

import copy
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, cast

from ..llm.client import extract_json, validate
from ..memory.manager import MemoryManager
from ..tools.registry import (
    Registry,
    ToolContext,
    ToolResult,
    page_bounds,
    recall_page_chars,
)
from ..utilities import argguard
from ..utilities.config import reply_limit
from ..utilities.util import clip, est_tokens
from ..utilities.util import run as run_cmd
from .apcm import (
    ContextBudgetError,
    Policy,
    Section,
    Sufficiency,
    classify_task,
    fit_sections,
    manifest_block,
    shown_source_lines,
)
from .prompting import GRAPH_SCHEMA, build_system, tool_schema
from .session import Session
from .skills import SkillLibrary
from .toolbook import ToolBook

LONG_OUT = ("shell", "run_tests", "python_eval", "read_notebook")
NO_REPLAY = {"ask_user", "git_log"}          # answers depend on the human / the real repository: never replay a cached result
VIEW_FLOOR = 1400                            # smallest per-result view in the fullest history level (chars)
VIEW_CEILING = 6000                          # full output remains available via recall_step
FINISH_GATE_LIMIT = 2                        # consecutive finish-gate refusals before an answer is accepted as unverified
RETRIEVAL_TOOLS = {
    "find_callers", "find_callees", "grep", "impact", "list_dir", "list_symbols",
    "language_dependencies", "language_symbols", "overview", "reach", "read_file",
    "read_symbol", "read_notebook", "repo_map", "retrieve", "search_code", "spec_check",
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
    verification: str = ""           # "" = gate satisfied, "weak" = no test covers the change, "unverified" = gate overridden


class AgentLoop:
    def __init__(self, ws, llm, registry: Registry, mem: MemoryManager, cfg, on_event=None, use_rag: bool = True,
                 session: Session | None = None, perms=None, ask_user=None, confirm_continue=None,
                 editor_call=None):
        self.ws, self.llm, self.mem, self.cfg = ws, llm, mem, cfg
        self.on_event = on_event or (lambda kind, data: None)
        self.use_rag, self.cancelled = use_rag, False
        self.session = session or Session()
        self.perms, self.ask_user, self.confirm_continue = perms, ask_user, confirm_continue
        self.editor_call = editor_call
        # The live Neovim bridge is meaningful only when the RPC/editor callback
        # is attached. Do not advertise an unusable tool or pay its schema cost
        # in terminal, CLI, and headless sessions.
        active_tools = (tool for tool in registry.tools.values()
                        if tool.name != "nvim" or editor_call is not None)
        self.reg = Registry(active_tools)
        self.names = self.reg.names()
        self.strict = bool(getattr(cfg, "strict_schema", True))
        self.schema = tool_schema(self.reg, cfg.max_also, self.strict)
        self._focus: tuple[str, bool] | None = None     # (tool, failed inside `also`) after a bad call: narrows the next decode
        self._choices: tuple[str, list] | None = None  # (tool, ids) after an ambiguous symbol name
        self._last_problem = ""
        self.book: ToolBook = getattr(ws, "toolbook", None) or ToolBook()
        self.skills = SkillLibrary(cfg.state_dir / "skills.json") if getattr(cfg, "use_skills", True) else None
        self.policy = classify_task("")
        self.suff = Sufficiency(self.policy)
        self.state_v = 0
        self.fence = secrets.token_hex(4)          # per-run tool-output delimiter token (see build_system)
        self._view_cap = VIEW_FLOOR                # chars of one tool result shown in the fullest history level
        self._est_ratio = 1.0                      # server-reported / estimated prompt tokens (>= 1 shrinks budgets)
        self._last_manifest = None
        self._ctx = None
        self._attach_notes: list[str] = []

    # ------------------------------------------------------------------ window / budgets
    def _window(self) -> int:
        """Planning window: the configured one, clamped to the model's maximum / loaded context when the client knows it."""
        window = int(self.cfg.num_ctx)
        sent = getattr(self.llm, "num_ctx", None)               # the window the client actually requests from the server
        if isinstance(sent, int) and not isinstance(sent, bool) and sent > 0:
            window = min(window, sent)
        probe = getattr(self.llm, "window", None)
        if callable(probe):
            try:
                known = probe()
            except Exception:
                known = None
            if isinstance(known, int) and not isinstance(known, bool) and known > 0:
                window = min(window, known)
        return window

    def _reply_tokens(self) -> int:
        return reply_limit(self.cfg, self._window())

    def _available(self) -> int:
        """Estimated prompt tokens that fit: window minus the reply reserve, corrected by the observed estimate ratio."""
        return int((self._window() - self._reply_tokens()) / max(1.0, self._est_ratio))

    def _calibrate(self, stats, estimated: int):
        """Compare the server-reported prompt size with our estimate; adjust the ratio and warn near the window."""
        actual = getattr(stats, "prompt_tokens", None)
        if not isinstance(actual, int) or isinstance(actual, bool) or actual <= 0 or estimated <= 0:
            return
        ratio = actual / estimated
        self._est_ratio = max(0.5, min(3.0, 0.5 * self._est_ratio + 0.5 * ratio))
        window = self._window()
        if actual >= 0.9 * (window - self._reply_tokens()):
            message = (f"the server counted {actual} prompt tokens (estimated {estimated}); that is close to the "
                       f"{window}-token window, so later prompts are planned smaller")
            self.on_event("context_warning", {"prompt_tokens": actual, "estimated": estimated, "window": window,
                                              "message": message})
            self.on_event("context", {"notes": [message]})          # rendered by the terminal UI

    def _impacted_tests(self, files) -> list[str]:
        idx, graph = self.ws.index, self.ws.graph
        files = set(files)
        ids = [sid for sid, s in idx.symbols.items() if s.file in files]
        tests = list(graph.tests_for(ids)) if ids else []
        for f in files:
            mod = idx.symbols.get(f"{f}::<module>")
            if mod is not None and getattr(mod, "is_test", False):
                tests.append(f)
        return list(dict.fromkeys(tests))

    def _commit_files(self, r) -> list[str]:
        files = list((getattr(r, "receipt", None) or {}).get("files") or [])
        if files:
            return files
        rc, out = run_cmd(["git", "diff", "--name-only", "HEAD~1", "HEAD"], self.ws.sb.path, 30)
        return [line.strip() for line in out.splitlines() if line.strip()] if rc == 0 else []

    def _shown_reads(self, tool: str, r, text: str) -> list:
        """Structured read ranges, limited to the lines the model actually sees of this result."""
        reads = []
        for path, first, last in getattr(r, "reads", None) or []:
            if first is None or last is None or len(text) <= self._view_cap or tool not in ("read_file", "read_symbol"):
                reads.append((path, first, last))
                continue
            shown = shown_source_lines(tool, text, 0, self._view_cap)
            if shown:
                reads.append((path, max(first, shown[0]), min(last, shown[1])))
        return reads

    def _request_schema(self) -> dict:
        """The decoding schema for the next request: normally the full one; after a bad call, narrowed to that tool."""
        if self._choices:
            tool, ids = self._choices
            return tool_schema(self.reg, 0, True, focus=tool, choices=ids)
        if self._focus and self._focus[0] in self.reg.tools:
            tool, in_also = self._focus
            return tool_schema(self.reg, 0, self.strict) if in_also else tool_schema(self.reg, self.cfg.max_also, True, focus=tool)
        return self.schema

    @staticmethod
    def _safe_repair(spec, args):
        try:
            return argguard.repair_args(spec, args)
        except Exception:
            return args, []

    def _normalize_reply(self, data) -> tuple[object, dict]:
        """Run argument alias normalisation BEFORE schema validation, so a known alias is repaired, not rejected."""
        if not isinstance(data, dict):
            return data, {}
        data = cast(dict[str, Any], copy.deepcopy(data))
        try:
            data, shape_notes = argguard.repair_reply(data, self.reg, repair_arguments=False)
        except Exception:                                   # a repair helper must never take the agent loop down
            shape_notes = []
        fixes = {0: shape_notes} if shape_notes else {}
        calls = [data.get("action")] + (list(data.get("also")) if isinstance(data.get("also"), list) else [])
        for i, call in enumerate(cast(list[Any], calls)):
            if isinstance(call, dict) and isinstance(call.get("args"), str) and isinstance(call.get("tool"), str):
                call["args"], parsed = self._safe_repair(self.reg.tools.get(call["tool"]), call["args"])   # args sent as a JSON string
                if parsed:
                    fixes[i] = fixes.get(i, []) + parsed
            if not isinstance(call, dict) or not isinstance(call.get("tool"), str) or not isinstance(call.get("args"), dict):
                continue
            spec = self.reg.tools.get(call["tool"])
            if spec is None:
                if call["tool"] == "final":
                    call["args"], notes = self._safe_repair(None, call["args"])
                    if notes:
                        fixes[i] = fixes.get(i, []) + notes
                continue
            try:
                call["args"], notes = self.book.normalize(call["tool"], call["args"], spec, self.ws.sb.path)
            except ValueError:
                continue
            # then the schema-driven repair: near-miss names (`type` -> `cell_type`), decorative extras, enum case, number strings
            call["args"], more = self._safe_repair(spec, call["args"])
            notes = list(notes) + more
            if notes:
                fixes[i] = fixes.get(i, []) + notes
        return data, fixes

    @property
    def got(self):
        return self.session.got

    # ------------------------------------------------------------------ prompt
    def _system(self, task: str = "") -> str:
        rules = list(self.ws.con.invariants) + list(self.ws.con.notes)
        mode = self.perms.mode if self.perms is not None else "ask"
        return build_system(self.reg, mode, rules, self.policy if task else None, self.book, self._window(),
                            gen_reserve=self._reply_tokens(), fence=self.fence)

    def _view(self, s: Step, limit: int) -> str:
        o = s.obs
        if len(o) <= limit:
            return o
        # recall_step pages are sized to the view; a page is never clipped again while it still fits the fullest view
        if s.tool == "recall_step" and len(o) <= max(limit, self._view_cap):
            return o
        bounds = page_bounds(o, recall_page_chars(self._view_cap))

        def part_at(offset: int) -> int:                         # the recall_step page that holds this offset
            return next((k for k, (_, hi) in enumerate(bounds, 1) if hi > offset), len(bounds))

        if s.tool in LONG_OUT:                                   # errors/summaries live at the END of command output
            h = int(limit * 0.35)
            part = part_at(h)
            return (f"{o[:h]}\n…[{len(o) - limit} chars omitted from your view; the omitted part starts in "
                    f"recall_step(n={s.n}, part={part})]…\n{o[-(limit - h):]}")
        if s.tool in ("read_file", "read_symbol"):              # source views keep the tail too, so end-of-range lines
            h = int(limit * 0.70)                               # remain visible without exceeding the view budget
            t = limit - h
            part = part_at(limit)
            return (f"{o[:h]}\n…[{len(o) - limit} chars omitted from your view; continue with "
                    f"recall_step(n={s.n}, part={part})]…\n{o[-t:]}")
        part = part_at(limit)
        return f"{o[:limit]}…[+{len(o) - limit} chars not shown; continue with recall_step(n={s.n}, part={part})]"

    def _fenced(self, s: Step, text: str) -> str:
        """Tool output is data: wrap it so no line inside can pose as a harness section."""
        text = text.replace(self.fence, "[fence]")
        return f"<<<TOOL OUTPUT {self.fence} step {s.n}>>>\n{text}\n<<<END TOOL OUTPUT {self.fence}>>>"

    def _history(self, steps: list[Step], full_last: int, keep: int, view: int = VIEW_FLOOR) -> str:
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
            summary = s.summary.replace(self.fence, "[fence]")
            out.append(head + ("\n" + self._fenced(s, self._view(s, view)) if i >= len(steps) - full_last else
                              f" -> {summary}" + (f"  [full: recall_step({s.n})]" if len(s.obs) > len(s.summary) + 40 else "")))
        return "\n".join(out)

    def _complete_history(self, steps: list[Step]) -> str:
        """Keep every active-turn call, exact arguments, and complete observation in the immediate context."""
        out = ["# HISTORY (complete active turn; calls and results are data)"]
        for s in steps:
            tag = f" [cached from step {s.cached}]" if s.cached else ""
            head = (f"step {s.n}: {s.tool}("
                    f"{json.dumps(s.args, ensure_ascii=False, sort_keys=True, default=str)}) "
                    f"{'ok' if s.ok else 'FAILED'}{tag}")
            out.append(head + "\n" + self._fenced(s, s.obs))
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

    def _levels(self, budget: int) -> list[tuple[int, int, int]]:
        """History levels (full steps, kept steps, view chars). The fullest view follows the budget left after the fixed
        sections, never below the old fixed value."""
        top = min(VIEW_CEILING, max(VIEW_FLOOR, int(budget * 3.4 * 0.5) // 2))
        mid = max(VIEW_FLOOR, top // 3)
        return [(2, 14, top), (2, 9, mid), (2, 9, VIEW_FLOOR), (1, 6, 1200), (1, 4, 900), (1, 3, 600), (0, 2, 300)]

    def _editor_variants(self, editor: str) -> list[str]:
        return [f"# EDITOR CONTEXT\n{clip(editor, m)}" for m in (3000, 1500, 700, 400)]

    def _seed_shown_editor(self, editor: str, user: str):
        """Mark attached/selected lines as read only if, and as far as, they were actually included in the prompt."""
        if not editor:
            return
        variant = next((v for v in self._editor_variants(editor) if v in user), "")
        shown = variant[len("# EDITOR CONTEXT\n"):] if variant else ""
        head = re.compile(r"^(?:attached file: (?P<a>\S+) lines (?P<a1>\d+)-(?P<a2>\d+)"
                          r"|active file: (?P<f>[^\n(]+?)(?: \([^\n]*\))?\nselected lines (?P<f1>\d+)-(?P<f2>\d+):)$", re.MULTILINE)
        marks = list(head.finditer(editor))
        for i, m in enumerate(marks):
            path = (m.group("a") or m.group("f") or "").strip()
            first = int(m.group("a1") or m.group("f1"))
            stop = marks[i + 1].start() if i + 1 < len(marks) else len(editor)
            body = editor[m.end() + 1:stop].split("\n") if m.end() < stop else []
            body = body[:max(0, int(m.group("a2") or m.group("f2")) - first + 1)]    # the block declares its own length
            prefix = editor[m.start():m.end()]
            k = 0
            for j in range(len(body), 0, -1):              # the longest complete prefix of the block that was shown
                candidate = prefix + "\n" + "\n".join(body[:j])
                if candidate in shown and (j == len(body) or candidate + "\n" in shown):
                    k = j
                    break
            if k:
                self.suff.mark_read(path, first, first + k - 1)
            if k < len(body):
                last = first + len(body) - 1
                self._attach_notes.append(
                    f"attachment {path}:{first}-{last} was not included (dropped to fit the window)" if not k else
                    f"attachment {path}:{first}-{last} was cut to lines {first}-{first + k - 1} to fit the window")
        # VS Code selections carry text, not line numbers: locate the selected text in the file.
        sel = re.search(r"^active file: (?P<f>[^\n]+?)(?: \([^\n]*\))?\nselected text:\n(?P<t>.*?)(?=\ndiagnostic line |\Z)",
                        editor, re.MULTILINE | re.DOTALL)
        if sel and sel.group("t").strip() and ("selected text:\n" + sel.group("t")) not in shown:
            self._attach_notes.append(f"the selection in {sel.group('f').strip()} was not fully included (dropped to fit the window)")
        if sel and sel.group("t").strip() and ("selected text:\n" + sel.group("t")) in shown:
            path = sel.group("f").strip()
            try:
                content = (self.ws.sb.path / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return
            pos = content.find(sel.group("t"))
            if pos >= 0:
                first = content.count("\n", 0, pos) + 1
                self.suff.mark_read(path, first, first + sel.group("t").count("\n"))

    def _sections(self, task, editor, cards, steps, n, max_steps, note, budget: int = 0) -> list[Section]:
        sess, got = self.session, self.got
        S: list[Section] = []
        S.append(Section("conversation", [sess.conversation_block(m) for m in (1400, 900, 400)] + [""], 4,
                         labels=["", "earlier turns shortened (recall_step n for detail)", "earlier turns heavily shortened (recall_step n)",
                                 "earlier turns not shown (recall_step n)"]))
        if cards:
            S.append(Section("cards", ["# RETRIEVED CARDS (structured RAG)\n" + clip(cards, m) for m in (2400, 1000)] + [""], 3,
                             labels=["", "retrieval cards shortened (use retrieve for more)", "retrieval cards not shown (use retrieve / search_code)"]))
        S.append(self._book_section("symbols", self.ws.book.context_block(), lambda: self.ws.book.block(task, 900)))
        S.append(self._book_section("playbook", self.book.context_block(), lambda: self.book.block(900)))
        if self.skills is not None:
            S.append(Section("recipes", [self.skills.block(task, self.policy.name, 600), ""], 2, labels=["", "proven recipes not shown"]))
        S.append(Section("task", [f"# TASK\n{task}"], 10, essential=True))
        if editor:
            S.append(Section("editor", self._editor_variants(editor), 6,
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
            S.append(Section("history", [self._complete_history(steps)], 10, essential=True))
        used = [str(s.args["symbol"]) for s in steps if s.ok and isinstance(s.args, dict) and s.args.get("symbol")]
        tests = self.ws.book.tests_block(self.ws.book.task_symbols(task, used))
        if tests:
            S.append(Section("tests", [tests, ""], 3, labels=["", "linked test names not shown (use impact)"]))
        if got is None:
            q = task
            graph = []
        else:
            focus = got.focus()
            q = task + " " + (focus.text if focus else "")
            graph = ["# REASONING GRAPH\n" + got.render(m) for m in (1500, 700, 300)]
        S.append(Section("memory", [self.mem.block(q, max_chars=m) for m in (2400, 900)] + [""], 5,
                         labels=["", "memory notes/facts shortened (recall tool)", "memory notes/facts not shown (recall tool)"]))
        if graph:
            S.append(Section("graph", graph, 6,
                             labels=["", "reasoning graph shortened (/graph shows all)", "reasoning graph reduced to its focus"]))
        return S

    # Stable and append-only sections come first and per-step ones last, so the server can reuse its prompt cache.
    ORDER = ["symbols", "conversation", "cards", "recipes", "task", "editor", "history", "notebook_selectors", "gathered", "playbook", "status", "tests", "memory", "graph"]

    def _book_section(self, name: str, full: str, compact) -> Section:
        """The full book while it takes at most half of the prompt window, else a short block, so a small window
        still runs."""
        text = full if est_tokens(full) <= self._available() // 2 else compact()
        return Section(name, [text], 10, essential=True)

    def _fit(self, system, task, editor, cards, steps, n, max_steps, note) -> str:
        """Fit both prompt messages under the estimated context limit or fail before calling the model."""
        footer = (f"# NOTE\n{note}\n\n" if note else "") + f"Step {n} of {max_steps}. Reply with the JSON object."
        available = self._available()
        base_tokens = est_tokens(system)
        footer_tokens = est_tokens(footer)
        budget = available - est_tokens(system + "\n\n" + footer) - 2
        if budget <= 0:
            raise ContextBudgetError(
                "mandatory context cannot fit: no prompt budget remains "
                f"(available={available}, system≈{base_tokens}, footer≈{footer_tokens}, note_chars={len(note)})"
            )
        self._view_cap = self._levels(budget)[0][2]
        if self._ctx is not None:
            self._ctx.view_chars = self._view_cap
        sections = self._sections(task, editor, cards, steps, n, max_steps, note, budget)
        for _ in range(32):
            text, notes = fit_sections(sections, budget, self.ORDER)
            man = manifest_block(notes, budget_tokens=max(0, budget - est_tokens(text)))
            user = "\n\n".join(x for x in (text, man, footer) if x)
            if est_tokens(system + "\n\n" + user) <= available:
                self._last_manifest = notes
                self._seed_shown_editor(editor, user)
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

        def rel(value) -> str:
            p = str(value or "").strip().replace("\\", "/")
            while p.startswith("./"):                        # remove only an exact leading "./" (keeps .github/...)
                p = p[2:]
            return p

        if tool == "edit":
            pairs = [(rel(e.get("file", "")), e.get("search")) for e in (args.get("edits") or []) if isinstance(e, dict)]
        else:
            pairs = [(rel(args.get("path", "")), None)]
        pairs = [(f, s) for f, s in pairs if f and (root / f).is_file()]
        files = list(dict.fromkeys(f for f, _ in pairs))
        un = self.suff.unread(files)
        if un:
            return (f"READ FIRST: you have not read {', '.join(un)} in this session, so the text you want to replace would be a guess. "
                    f"Call read_symbol(symbol=<the function/class you will change>) or read_file(path=\"{un[0]}\", start=1, end=120), "
                    f"then repeat the edit with `search` copied exactly from that result.")
        for f, search in pairs:                              # the edit location must overlap lines actually shown
            if not isinstance(search, str) or not search.strip():
                continue
            try:
                content = (root / f).read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            except OSError:
                continue
            pos = content.find(search.replace("\r\n", "\n"))
            if pos < 0:
                continue                                     # the edit tool reports a missing search text itself
            first = content.count("\n", 0, pos) + 1
            last = first + search.strip("\n").count("\n")
            if self.suff.unread_at(f, first, last):
                shown = ", ".join(f"{a}-{b}" if b < 10 ** 8 else "all" for a, b in self.suff.ranges.get(f, [])) or "none"
                return (f"READ FIRST: the text you want to replace is at {f} lines {first}-{last}, but you were only shown "
                        f"lines {shown} of that file. Call read_file(path=\"{f}\", start={max(1, first - 10)}, end={last + 10}) "
                        f"or read_symbol on the enclosing function, then repeat the edit with `search` copied from that result.")
        return ""

    # ------------------------------------------------------------------ run
    def run(self, task: str, max_steps: int | None = None, editor: str = "") -> AgentResult:
        cfg, sess, emit = self.cfg, self.session, self.on_event
        limit = max_steps or cfg.max_steps
        got = sess.graph(task)
        got.new_turn(task, sess.step_no)
        turn = sess.begin_turn(task)
        t_start, commits_before = time.time(), len(self.ws.commits)
        self.mem.ledger.invalidate(self.ws.index, self.ws.graph)
        ctx = ToolContext(self.ws, self.mem, cfg, self.llm, got, self.perms, sess, self.ask_user, emit,
                          editor=self.editor_call)
        self._ctx = ctx
        self.policy = classify_task(task)
        if self.perms is not None and self.perms.mode == "plan":
            self.policy = Policy(self.policy.name + "+plan", True, ("map", "read"),
                                 "Read-only planning: inspect the target and return an actionable plan without changing files.")
        self.suff = Sufficiency(self.policy)
        self.suff.impacted = cast(Any, self._impacted_tests)
        # Attached/active files count as read only after prompt fitting, for the lines actually included (see _fit).
        emit("task_plan", {"task": task, "items": self.suff.plan()})
        system = self._system(task)
        steps: list[Step] = []
        cards = ""

        def finish(answer: str, ok: bool, stopped: str, verification: str = "") -> AgentResult:
            sess.end_turn(answer, stopped, time.time() - t_start, list(self.ws.commits[commits_before:]))
            self.mem.ledger.save()
            self.book.mark(sess.id, turn=turn["n"])               # recipe distillation for this turn happens live (below)
            self.book.save()
            if self.skills is not None and ok and stopped == "final":
                try:
                    sk = self.skills.distill(task, self.policy.name, [{"tool": x.tool, "args": x.args, "ok": x.ok} for x in steps if not x.cached],
                                             len(self.ws.commits) > commits_before, ok)
                    if sk:
                        emit("skill", {"recipe": sk["recipe"], "wins": sk["wins"]})
                except Exception:
                    pass
            return AgentResult(answer, ok, steps, self.ws.patch() if (self.ws.commits or not ok) else "", stopped, verification)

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
        attach_told: set[str] = set()
        self._attach_notes = []
        repeats = invalid = unreachable = turn_i = gate_refusals = 0
        temp, note = self.cfg.temperature, ""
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
                estimated = est_tokens(system) + est_tokens(user)
                emit("thinking", {"turn": turn_i, "limit": limit, "prompt_tokens": estimated})
                if self._attach_notes:                      # tell the user, not only the model, that an attachment was dropped
                    fresh = [x for x in dict.fromkeys(self._attach_notes) if x not in attach_told]
                    attach_told.update(fresh)
                    self._attach_notes = []
                    if fresh:
                        emit("context", {"notes": fresh})
                if self._last_manifest and turn_i == 1 or (self._last_manifest and self._last_manifest != getattr(self, "_shown_manifest", None)):
                    emit("context", {"notes": self._last_manifest})
                    self._shown_manifest = list(self._last_manifest)
                reply_tokens = self._reply_tokens()
                res = self.llm.chat(msgs, schema=self._request_schema(), temperature=temp, max_tokens=reply_tokens, purpose="agent",
                                    on_token=lambda t: emit("token", {"text": t}))
                self._calibrate(getattr(res, "stats", None), estimated)
                kind = getattr(res, "kind", "") or ""
                pre_fixes: dict = {}
                if not res.ok and kind == "schema" and isinstance(res.data, dict):
                    res.ok, res.error = True, ""                 # re-checked below, after alias normalisation
                if res.ok:
                    try:
                        if res.data is None:
                            if not isinstance(res.text, str):
                                raise ValueError("response text must be a string")
                            res.data = extract_json(res.text)
                        res.data, pre_fixes = self._normalize_reply(res.data)
                        errors = validate(res.data, self.schema)
                    except (ValueError, RecursionError) as exc:
                        res.ok, res.error, kind = False, f"invalid model response: {exc}", "parse"
                    else:
                        if errors:
                            res.ok, kind = False, "schema"
                            res.error = "agent response failed schema validation: " + "; ".join(errors[:3])
                if not res.ok:
                    turn_i -= 1                                   # a bad reply does not eat the step budget
                    error = str(res.error or "")
                    status = getattr(res, "http_status", None)
                    legacy_http = not kind and error.startswith("ollama:") and ("HTTP Error 4" in error or "HTTP Error 5" in error)
                    if (self._focus or self._choices) and kind == "http" and status == 400 and re.search(r"format|grammar|schema", error, re.I):
                        self._focus = self._choices = None         # the server refused the narrowed schema: use the normal one
                        continue
                    if self.strict and ((kind == "http" and status == 400 and re.search(r"format|grammar|schema", error, re.I))
                                        or legacy_http):
                        # the server rejected the per-tool schema (older Ollama / llama.cpp grammar limits): degrade, do not die
                        self.strict, self.schema = False, tool_schema(self.reg, cfg.max_also, False)
                        emit("schema_fallback", {"error": error})
                        continue
                    if kind in ("transport", "http", "server") or (not kind and error.startswith("ollama:")):
                        # Server/transport failures are not the model's fault: their own counter, never "invalid".
                        unreachable += 1
                        if unreachable >= 2:
                            if kind == "transport" or not kind:
                                return finish(f"The model server is unreachable ({error}). Is Ollama running?", False, "model-unreachable")
                            return finish(f"The model server returned an error twice in a row: {error}", False, "model-error")
                    else:
                        invalid += 1
                    # Formatting/schema failures are not improved by injecting sampling randomness.
                    # Preserve the configured session temperature while providing actionable diagnostics.
                    temp = self.cfg.temperature
                    detail = error[:500]
                    if kind == "truncated":
                        note = (
                            f"REPLY TRUNCATED: your previous reply hit the {reply_tokens}-token reply limit and was cut off, "
                            "so it was not executed. Do not repeat it. Make the next reply shorter: split a large write into "
                            "several smaller `edit` calls (one function or block per call), keep `thought` to one sentence, "
                            "and return a complete JSON object."
                        )
                    else:
                        try:
                            specific, bad_tool, bad_in_also = argguard.explain_failure(
                                self.reg, res.data if isinstance(res.data, dict) else None, [error])
                        except Exception:
                            specific, bad_tool, bad_in_also = "", None, False
                        repeated = bool(self._last_problem) and specific == self._last_problem
                        self._last_problem = specific
                        self._focus = (bad_tool, bad_in_also) if bad_tool else None
                        note = (
                            ("REPEATED MISTAKE: your last reply failed for exactly the same reason. Do not resend it; apply every fix below.\n"
                             if repeated else "")
                            + "RESPONSE RECOVERY: Your previous response was rejected by the harness and NOT executed. "
                            f"Failure: {detail}\n{specific}\n"
                            "Return ONE fresh complete JSON object. No prose, markdown fences or code outside it."
                        )
                    raw = res.text if isinstance(res.text, str) else ""
                    emit("invalid", {
                        "n": turn_i + 1, "error": error, "count": invalid, "kind": kind,
                        "raw_response": raw[:4000], "raw_truncated": len(raw) > 4000,
                        "response_meta": getattr(res, "response_meta", {}) or {},
                        "temperature": temp,
                    })
                    if invalid >= cfg.invalid_limit:
                        return finish(f"The model could not produce valid actions ({invalid} invalid replies in a row). Last problem: {error[:300]}", False, "invalid-json")
                    continue
                invalid = unreachable = 0
                self._focus = self._choices = None
                self._last_problem = ""
                temp, note = 0.2, ""
                d = res.data
                assert isinstance(d, dict)
                thought = str(d.get("thought", ""))
                graph_errs = got.apply_ops(d.get("graph", []), sess.step_no)     # evidence may only cite EXECUTED steps
                if got.changes or graph_errs:
                    emit("graph", {"changes": list(got.changes), "errors": graph_errs})
                action = d.get("action")
                assert isinstance(action, dict)
                tool = action.get("tool")
                if not isinstance(tool, str):
                    continue
                args = action.get("args") or {}
                if tool == "final":
                    ans = str(args.get("answer") or thought) if isinstance(args, dict) else thought
                    gate = (self.suff.finish_gate() if not (self.perms is not None and self.perms.mode == "plan") else "")
                    if gate and gate_refusals < FINISH_GATE_LIMIT:  # deterministic plan gate
                        gate_refusals += 1
                        note = gate
                        emit("gate", {"message": gate})
                        continue
                    if gate:
                        # Refused twice already: accept the answer, but say plainly that it is not verified.
                        emit("gate_override", {"message": gate, "refusals": gate_refusals})
                        ans = f"{ans}\n\n[NOT VERIFIED: the harness accepted this answer after {gate_refusals} refusals; {gate}]"
                        emit("final", {"answer": ans})
                        return finish(ans, True, "final-unverified", "unverified")
                    verification = ""
                    if self.suff.weak:
                        verification = "weak"
                        ans = f"{ans}\n\n[WEAKLY VERIFIED: no existing test covers the changed files ({', '.join(sorted(self.suff.pending))})]"
                    emit("final", {"answer": ans})
                    return finish(ans, True, "final", verification)
                gate_refusals = 0
                also_value = d.get("also")
                also = also_value if isinstance(also_value, list) else []
                calls = [(tool, args, False)] + [
                    (str(c.get("tool")), c.get("args") or {}, True)
                    for c in also[:cfg.max_also] if isinstance(c, dict)
                ]
                skipped = []
                runnable = []
                for idx, (tool, args, is_also) in enumerate(calls):
                    spec = self.reg.tools.get(tool)
                    if is_also and (spec is None or not spec.readonly or spec.local_only):
                        skipped.append(tool)
                        continue
                    runnable.append((idx, tool, args, is_also))
                for pos, (idx, tool, args, is_also) in enumerate(runnable):
                    argument_error = ""
                    if not isinstance(args, dict):
                        argument_error, args = "tool arguments must be an object", {}
                    spec = self.reg.tools.get(tool)
                    try:
                        args, fixes = self.book.normalize(tool, args, spec, self.ws.sb.path)
                    except ValueError as exc:
                        argument_error, fixes = str(exc), []
                    fixes = list(pre_fixes.get(idx, [])) + list(fixes)
                    n = sess.step_no + 1
                    emit("action", {"n": n, "tool": tool, "args": args, "also": is_also, "thought": thought if idx == 0 else ""})
                    t0 = time.time()
                    replayable = tool not in NO_REPLAY and not (tool == "shell" and args.get("where") == "repo")
                    sig = (tool, json.dumps(args, sort_keys=True, default=str), self.state_v)
                    cached = 0
                    ev = ""
                    prefix = ("[args fixed: " + "; ".join(fixes) + "]\n") if fixes else ""
                    if replayable and sig in seen:
                        repeats += 1
                        k, p_ok, p_obs, p_disp, p_reads = seen[sig]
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
                        for path, first, last in p_reads:      # the replayed result is shown again: keep the gate's record in step
                            self.suff.mark_read(path, first, last)
                        disp, cached = p_disp, k
                        note = (f"DUPLICATE RECOVERY: {tool} with these exact arguments already ran at step {k}. "
                                "Its cached result is included in the latest tool observation above. Read and use "
                                "that result; do not call this same request again or retrieve the same step again. "
                                "Choose the next missing item, perform the required verification, or synthesize "
                                "the answer from the evidence already returned.")
                        streamed = False
                        emit("nudge", {"n": n, "repeats": repeats, "of": k, "replayed": True})
                    else:
                        blocked = self._gate(tool, args)
                        if blocked:
                            # A refused call made no progress: it counts toward the loop limit like a repeat.
                            repeats += 1
                            if repeats >= cfg.loop_limit:
                                return finish(f"Stopped: {repeats} consecutive calls made no progress (the last was refused: "
                                              f"{blocked[:160]}).", False, "loop")
                        else:
                            repeats = 0
                        commits_at = len(self.ws.commits)
                        if blocked:
                            r = ToolResult(False, blocked, mutated=False)
                            emit("gate", {"message": blocked})
                        elif argument_error:
                            r = ToolResult(False, f"invalid tool arguments: {argument_error}", mutated=False)
                        else:
                            r = self.reg.call(tool, args, ctx)
                        if r.receipt.get("symbol_choices") and "symbol" in (spec.params if spec else {}):
                            self._choices = (tool, r.receipt["symbol_choices"])
                        r_ok, obs, disp, streamed = r.ok, r.output, r.display, r.streamed
                        committed = len(self.ws.commits) > commits_at
                        mutated = r.mutated if r.mutated is not None else bool(spec and not spec.readonly)
                        # Only a call that actually changed something advances the state: identical failures repeat.
                        changed = committed or (mutated and (r_ok or (tool == "shell" and args.get("where") == "repo")))
                        if changed:
                            self.state_v += 1
                            self.mem.ledger.invalidate(self.ws.index, self.ws.graph)
                        sha = lambda files: {f: self.ws.index.files[f].sha for f in files if f in self.ws.index.files}
                        for text, files in r.facts:
                            self.mem.ledger.add(text, f"step {n} {tool}", sha(files))
                        for subj, verb, obj, files, *ids in r.relations:
                            self.mem.ledger.add(f"{subj} {verb} {obj}", f"step {n} {tool}", sha(files), "relation",
                                                {"a": ids[0][0], "b": ids[0][1]} if ids else None)
                        reads = self._shown_reads(tool, r, prefix + obs) if r_ok else []
                        if not blocked and replayable:             # a refusal is not a result: the same call may be right after reading
                            seen[sig] = (n, r_ok, obs, disp, reads)
                        self.book.record(tool, args, r_ok, obs)
                        self.suff.note(tool, args, r_ok, obs, mutated=mutated, committed=committed,
                                       files=self._commit_files(r) if committed else [], reads=reads,
                                       receipt=getattr(r, "receipt", None) or {})
                        emit("task_progress", {"items": self.suff.plan()})
                        try:                                       # the COMPLETE output, immutable, addressable by id
                            files = {f: sha1v for f, sha1v in sha([m for _, fs in r.facts for m in fs]).items()}
                            ev = self.ws.evidence.put("step", f"session {sess.id} step {n} {tool}", disp if disp is not None else obs, files)
                        except Exception:
                            ev = ""
                    obs = prefix + obs
                    if idx == 0 and graph_errs:
                        obs += "\n[graph] " + "; ".join(graph_errs[:3])
                    if skipped and pos == len(runnable) - 1:       # before the step is saved, so the note persists
                        obs += f"\n[also] skipped {skipped}: only read-only calls can be batched with `also`."
                    st = Step(n, thought if idx == 0 else "", tool, args, r_ok, obs, time.time() - t0, res.stats if idx == 0 else None,
                              turn["n"], disp, streamed, is_also, cached, ev)
                    steps.append(st)
                    sess.record_step(st)
                    self.book.mark(sess.id, step=n)                 # recorded live: `nsoh learn` must not count it again
                    emit("step", {"step": st})
        except KeyboardInterrupt:
            emit("interrupted", {})
            return finish("Interrupted by you. The session is saved; the work so far (graph, facts, steps) is kept.", False, "interrupted")
