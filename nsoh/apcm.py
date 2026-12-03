"""APCM - Autonomous Prehensile Context Management (v0.4).

v0.3 stored plenty but could not reliably present the right thing at the moment of decision: oversized functions were
cut from the end, history lines were clipped to 120 chars, repair feedback to 2,600 chars, `/compact` deleted stored
output, and a prompt that still did not fit was blindly sliced in the middle. v0.4 separates two things:

  EVIDENCE   what happened (source, tool output, test logs, diffs): immutable, content-addressed, provenance-tracked,
             never destroyed, retrievable in full and in pages by id (`E17`).
  PRESENTATION what the model sees THIS step: assembled from sections with priorities, shrunk in explicit levels,
             and accompanied by a CONTEXT MANIFEST that says what was reduced or left out and how to get it back.

Around those two sits the "prehensile" part: a deterministic controller (outside the model's control) that

  * classifies the task and picks a context POLICY (debug / edit / refactor / explain / math),
  * assesses SUFFICIENCY ("have: target source; missing: reproduction, callers") and shows that to the model,
  * enforces READ-BEFORE-EDIT (an edit that quotes code the model never read is refused with instructions),
  * windows oversized source by relevance instead of truncating its tail (every elided range is addressable).

Pure stdlib, no model calls.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from .textio import read_file, scrub
from .util import est_tokens, sha1, split_ident

# =============================================================================================== evidence store


class EvidenceStore:
    """Append-only. Rows are never updated or deleted; `compact` in the session only references them."""

    PAGE = 2400

    def __init__(self, path):
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS ev(
            id INTEGER PRIMARY KEY, sha TEXT, kind TEXT, source TEXT, files TEXT, ts REAL, nchars INTEGER, text TEXT)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS ev_sha ON ev(sha)")
        self.db.commit()

    def put(self, kind: str, source: str, text: str, files: dict | None = None) -> str:
        """Store (deduplicated by content) and return the evidence id `E<n>`."""
        text = scrub(text or "")
        sha = sha1(f"{kind}\0{source}\0{text}")
        row = self.db.execute("SELECT id FROM ev WHERE sha=?", (sha,)).fetchone()
        if row:
            return f"E{row[0]}"
        cur = self.db.execute("INSERT INTO ev(sha,kind,source,files,ts,nchars,text) VALUES(?,?,?,?,?,?,?)",
                              (sha, kind, source[:200], json.dumps(files or {}), time.time(), len(text), text))
        self.db.commit()
        return f"E{cur.lastrowid}"

    @staticmethod
    def _num(eid) -> int | None:
        m = re.fullmatch(r"[Ee]-?(\d+)", str(eid).strip())
        return int(m.group(1)) if m else None

    def get(self, eid) -> dict | None:
        n = self._num(eid)
        r = self.db.execute("SELECT id,kind,source,files,ts,nchars,text FROM ev WHERE id=?", (n,)).fetchone() if n else None
        return None if not r else {"id": f"E{r[0]}", "kind": r[1], "source": r[2], "files": json.loads(r[3] or "{}"),
                                   "ts": r[4], "nchars": r[5], "text": r[6]}

    def page(self, eid, part: int = 1) -> tuple[str, int] | None:
        e = self.get(eid)
        if not e:
            return None
        pages = max(1, -(-e["nchars"] // self.PAGE))
        part = max(1, min(part, pages))
        return e["text"][(part - 1) * self.PAGE: part * self.PAGE], pages

    def status(self, eid, index) -> str:
        """Return CURRENT, STALE, INVALIDATED, UNAVAILABLE, or UNVERIFIED for source-backed evidence."""
        e = self.get(eid)
        files = e.get("files") if e else None
        if not isinstance(files, dict) or not files:
            return "UNVERIFIED"
        root = getattr(index, "root", None)
        if root is None:
            return "UNAVAILABLE"
        try:
            root = Path(root).resolve()
        except OSError:
            return "UNAVAILABLE"
        for rel, expected in files.items():
            if not isinstance(rel, str) or not isinstance(expected, str) or not expected:
                return "UNVERIFIED"
            rel = rel.replace("\\", "/")
            try:
                path = (root / rel).resolve()
                path.relative_to(root)
            except (OSError, ValueError):
                return "INVALIDATED"
            tf = read_file(path)
            if not tf.existed:
                if path.exists():
                    return "UNAVAILABLE"
                if any(name != rel and getattr(info, "sha", None) == expected
                       for name, info in getattr(index, "files", {}).items()):
                    return "INVALIDATED"
                return "INVALIDATED"
            actual = sha1(tf.text)
            indexed = getattr(index, "files", {}).get(rel)
            if indexed is None:
                return "UNAVAILABLE"
            indexed_sha = getattr(indexed, "sha", None)
            if not indexed_sha:
                return "UNVERIFIED"
            if actual != expected or indexed_sha != expected:
                return "STALE"
        return "CURRENT"

    def stale(self, eid, index) -> bool:
        """Fail closed: only evidence proven CURRENT can be treated as not stale."""
        return self.status(eid, index) != "CURRENT"

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM ev").fetchone()[0]

    def close(self):
        try:
            self.db.close()
        except Exception:
            pass


# =============================================================================================== sections + manifest


@dataclass
class Section:
    """One prompt block with progressively smaller variants (index 0 = fullest). `labels[i]` describes variant i for the manifest."""
    name: str
    variants: list
    priority: int = 5                    # higher = shrunk later
    essential: bool = False              # never dropped entirely
    labels: list = field(default_factory=list)
    level: int = 0

    @property
    def text(self) -> str:
        return self.variants[self.level]

    def label(self) -> str:
        return self.labels[self.level] if self.level < len(self.labels) else ""


class ContextBudgetError(RuntimeError):
    """Mandatory prompt context cannot fit within the configured budget."""


def fit_sections(sections: list[Section], budget_tokens: int, order: list[str] | None = None) -> tuple[str, list[str]]:
    """Fit content and its omission manifest without slicing structured or mandatory sections."""
    if budget_tokens <= 0:
        raise ContextBudgetError("mandatory context cannot fit: no prompt budget remains")
    # Work on private copies: fitting is a pure presentation operation and must
    # not mutate the caller's section definitions across retries or prompt turns.
    secs = []
    for source in sections:
        if not source.variants:
            continue
        pairs = []
        for i, variant in enumerate(source.variants):
            label = source.labels[i] if i < len(source.labels) else ""
            if not pairs or pairs[-1][0] != variant:
                pairs.append((variant, label))
        secs.append(Section(
            source.name,
            [variant for variant, _ in pairs],
            source.priority,
            source.essential,
            [label for _, label in pairs],
            0,
        ))

    names = order or [s.name for s in secs]
    by = {s.name: s for s in secs}

    def assemble():
        text = "\n\n".join(by[n].text for n in names if n in by and by[n].text)
        notes = [
            f"{s.name}: {s.label() or ('omitted to fit the window' if not s.text else f'reduced (level {s.level})')}"
            for s in secs if s.level > 0
            # A compact history block that already carries exact recall_step selectors
            # is self-describing; duplicating its long label in the manifest wastes budget.
            and not (s.name == "history" and "recall_step(n=" in s.text)
        ]
        manifest = manifest_block(notes, budget_tokens=max(0, budget_tokens - est_tokens(text)))
        full = "\n\n".join(part for part in (text, manifest) if part)
        return text, notes, est_tokens(full)

    while True:
        text, notes, total = assemble()
        if total <= budget_tokens:
            return text, notes
        # Compare every next reduction, including dropping a section already at its
        # smallest variant. A global "shrink everything before dropping anything"
        # pass can discard a high-priority short section while lower-priority
        # sections still occupy the prompt at their final variants.
        # Essential sections may still move to a smaller, non-empty variant;
        # they are protected from omission, not from compaction.
        # First compact every section that has a smaller declared variant.
        # Only after all such reductions are exhausted may optional sections be
        # omitted. Otherwise a low-priority history section can be deleted while
        # a higher-priority status section is still unnecessarily verbose.
        compactable = [s for s in secs if s.text and s.level < len(s.variants) - 1]
        if compactable:
            section = min(compactable, key=lambda s: (s.priority, -est_tokens(s.text)))
            section.level += 1
            continue
        droppable = [s for s in secs if s.text and not s.essential]
        if droppable:
            section = min(droppable, key=lambda s: (s.priority, -est_tokens(s.text)))
            section.variants.append("")
            section.labels.append((section.label() + "; " if section.label() else "") + "content omitted to fit; recover full output with the listed recall_step reference")
            section.level += 1
            continue
        raise ContextBudgetError(
            f"mandatory context cannot fit the configured budget ({total} estimated tokens exceeds {budget_tokens})"
        )


def manifest_block(notes: list[str], extra: list[str] | None = None,
                  budget_tokens: int | None = None) -> str:
    """Render recovery metadata within its own token allowance.

    The manifest is secondary to the task, evidence and instructions. It must never
    make otherwise-fitting mandatory prompt content fail to fit.
    """
    rows = list(extra or []) + list(notes)
    if not rows:
        return ""

    priority = ("history:", "gathered:", "status:", "editor:", "cards:", "conversation:")
    rows.sort(key=lambda row: next((i for i, prefix in enumerate(priority) if row.startswith(prefix)),
                                  len(priority)))

    compact = []
    for raw in rows:
        row = " ".join(str(raw).split())
        section, sep, detail = row.partition(":")
        if section in {"history", "gathered"}:
            refs = list(dict.fromkeys(re.findall(r"recall_step\(n=\d+\)", row)))
            if refs:
                row = f"{section}: " + ", ".join(refs)
            else:
                row = f"{section}: recover the full result with recall_step(n=<step>)"
        elif section == "status":
            # The status section itself remains in the prompt in compact form.
            row = "status: detailed status shortened"
        elif sep:
            detail = detail.split("; content omitted", 1)[0]
            row = f"{section}: {detail[:72]}".rstrip()
        if len(row) > 220:
            row = row[:217].rstrip() + "..."
        if row not in compact:
            compact.append(row)
    compact = compact[:6]

    header = "# CONTEXT MANIFEST (recovery paths)"
    if budget_tokens is None:
        return header + "\n" + "\n".join(f"- {row}" for row in compact)

    if budget_tokens <= est_tokens(header):
        return ""
    selected = []
    for row in compact:
        candidate = header + "\n" + "\n".join(f"- {item}" for item in selected + [row])
        if est_tokens(candidate) <= budget_tokens:
            selected.append(row)
    return header + ("\n" + "\n".join(f"- {row}" for row in selected) if selected else "")


# =============================================================================================== source windows


def window_source(src: str, budget_tokens: int, goal: str, symbol_id: str = "", part_lines: int = 110) -> tuple[str, dict]:
    """Show the most task-relevant lines of an oversized function instead of its first N lines.
    Always keeps the header (signature/docstring) and the tail (returns), picks middle chunks by relevance to the goal,
    and marks every elided range with the exact call that reads it. Returns (text, info)."""
    lines = src.split("\n")
    n = len(lines)
    avg = max(20.0, sum(len(l) for l in lines) / max(1, n) + 1)
    cap = max(12, int(budget_tokens * 3.4 / avg))
    if n <= cap:
        return src, {"shown": n, "total": n, "elided": []}
    head, tail = min(8, cap // 4), min(5, cap // 6)
    body = range(head, n - tail)
    chunk = max(5, (cap - head - tail) // 3)
    words = set(split_ident(goal))
    stab = {"return", "raise", "assert", "clamp", "clip", "eps", "epsilon", "nan", "inf", "norm", "grad", "detach", "stable", "if", "else"}
    scored = []
    for a in range(head, n - tail, chunk):
        b = min(n - tail, a + chunk)
        toks = set(t for l in lines[a:b] for t in split_ident(l))
        scored.append((len(words & toks) * 3 + len(stab & toks) * 0.5, a, b))
    picked, used = [], head + tail
    for sc, a, b in sorted(scored, key=lambda t: (-t[0], t[1])):
        if used + (b - a) > cap:
            continue
        picked.append((a, b))
        used += b - a
    picked.sort()
    out, cur, elided = list(lines[:head]), head, []
    for a, b in picked:
        if a > cur:
            elided.append((cur + 1, a))
            out.append(_marker(elided[-1], symbol_id, part_lines))
        out += lines[a:b]
        cur = b
    if cur < n - tail:
        elided.append((cur + 1, n - tail))
        out.append(_marker(elided[-1], symbol_id, part_lines))
    out += lines[n - tail:]
    return "\n".join(out), {"shown": used, "total": n, "elided": elided}


def _marker(rng: tuple[int, int], sid: str, part_lines: int) -> str:
    a, b = rng
    p1, p2 = (a - 1) // part_lines + 1, (b - 1) // part_lines + 1
    parts = f"part={p1}" if p1 == p2 else f"parts {p1}-{p2}"
    return f"    # ... lines {a}-{b} of the symbol NOT SHOWN ({b - a + 1} lines): read_symbol(\"{sid}\", {parts}) ..." if sid else \
        f"    # ... lines {a}-{b} NOT SHOWN ({b - a + 1} lines) ..."


# =============================================================================================== feedback fitter


def fit_feedback(parts: list[tuple[str, str, int]], budget_chars: int, store: EvidenceStore | None = None,
                 source: str = "repair") -> tuple[str, str]:
    """Fit (label, text, priority) parts into budget_chars. Nothing is silently dropped: parts that are shortened keep
    their head AND tail (errors live at the end), carry an explicit marker, and the FULL text is stored as evidence.
    Returns (text, evidence_id_or_empty)."""
    parts = [(l, scrub(t), p) for l, t, p in parts if t and t.strip()]
    if sum(len(t) + len(l) + 6 for l, t, _ in parts) <= budget_chars:
        return "\n".join(f"[{l}] {t}" if l else t for l, t, _ in parts), ""
    full = "\n\n".join(f"[{l}]\n{t}" for l, t, _ in parts)
    eid = store.put("feedback", source, full) if store else ""
    floor = 300
    weights = {i: max(1, p) * len(t) for i, (l, t, p) in enumerate(parts)}
    avail = max(budget_chars - sum(min(len(t), floor) + 40 for _, t, _ in parts), 0)
    wsum = sum(weights.values()) or 1
    out = []
    for i, (l, t, p) in enumerate(parts):
        share = min(len(t), floor + int(avail * weights[i] / wsum))
        if len(t) <= share:
            out.append(f"[{l}] {t}")
            continue
        h = int(share * 0.4)
        tl = share - h
        ref = f"; full text: {eid}" if eid else ""
        out.append(f"[{l}] {t[:h].rstrip()}\n[... {len(t) - share} chars omitted{ref}]\n{t[-tl:].lstrip()}")
    return "\n".join(out), eid


# =============================================================================================== policy + sufficiency


@dataclass
class Policy:
    name: str
    readonly: bool
    needs: tuple            # evidence kinds required before the work counts as grounded
    advice: str
    history_keep: int = 14


_RX = [
    ("debug", r"\b(why|bug|fail(s|ed|ing|ure)?|error|wrong|crash\w*|exception|traceback|unstable|instabilit\w*|nan|diverg\w*|regress\w*|broken|doesn'?t work|not working)\b"),
    ("refactor", r"\b(refactor\w*|rename|restructure|extract|move|clean ?up|dedup\w*|simplif\w*)\b"),
    ("create", r"\b(create|generate|scaffold)\b|\bnew (file|notebook|module|project)\b|\bwrite a new\b"),
    ("edit", r"^\s*(?:please\s+)?(?:edit|modify|change|update|implement|fix|repair|add|remove|delete|patch|rewrite|alter)\b|\b(?:need|want|please|should|must|help me|can you|could you)\s+(?:to\s+)?(?:edit|modify|change|update|implement|fix|repair|add|remove|delete|patch|rewrite|alter)\b|\b(?:add|edit|modify|change|update|implement|fix|repair|remove|delete|patch|rewrite|alter)\s+(?:a|an|the|this|that|these|those|new|existing)\b"),
    ("explain", r"\b(explain|inspect|look at|look into|read|how (does|do|is)|what (does|is|are)|where (is|are)|who calls|summar\w*|overview|document|describe|audit|review|investigate|analy[sz]e|list|find)\b"),
]
_MATH = re.compile(r"\b(gradient|equation|numerical|stability|loss|schedule|diffusion|derivation|tensor|shape|dtype|norm|bridge|drift|sde|ode)\b", re.I)
POLICIES = {
    "debug": Policy("debug", False, ("reproduce", "read", "callers", "change", "verify"),
                    "Reproduce the failure first (run_tests / python_eval / shell), read the failing code, check callers, only then edit."),
    "edit": Policy("edit", False, ("read", "callers", "change", "verify"),
                   "Read the target, check who calls it, make the smallest verified edit, then run the impacted tests."),
    "refactor": Policy("refactor", False, ("read", "callers", "change", "verify"),
                       "Read every symbol you will touch, list ALL callers (find_callers / impact) before changing a signature, run tests after."),
    "create": Policy("create", False, ("change", "verify"),
                     "Create the requested file with the typed creation tool, confirm the workspace commit, then verify it."),
    "explain": Policy("explain", True, ("map", "read"),
                      "Orient with repo_map/search_code, read the relevant symbols, then answer from what you read. Do not edit."),
    "answer": Policy("answer", True, (),
                     "Answer the user's request directly. Do not invent file changes or require editing for ordinary conversation."),
}


def classify_task(task: str) -> Policy:
    t = task.lower()
    for name, rx in _RX:
        if re.search(rx, t):
            pol = POLICIES[name]
            break
    else:
        pol = POLICIES["answer"]
    if _MATH.search(t) and not pol.readonly and "probe" not in pol.needs:
        pol = Policy(pol.name + "+math", pol.readonly, pol.needs + ("probe",),
                     pol.advice + " This is numerical code: also probe real values/shapes with python_eval before and after the change.")
    return pol


READ_TOOLS = {"read_symbol", "read_file", "retrieve"}
MAP_TOOLS = {"repo_map", "overview", "list_dir", "search_code", "list_symbols", "find_files"}
CALLER_TOOLS = {"find_callers", "impact", "reach"}
RUN_TOOLS = {"run_tests", "python_eval", "shell"}
WRITE_TOOLS = {"edit", "write_file", "edit_notebook_cell", "create_notebook", "add_notebook_cell"}
VERIFY_TOOLS = {"run_tests", "language_diagnostics", "execute_notebook"}
_FILE_IN_OBS = re.compile(r"(?:^|[\s`'\"(\[])((?:[\w.\-]+/)*[\w.\-]+\.py)\b")


class Sufficiency:
    """Deterministic task-progress controller; model claims never count as completed work."""

    def __init__(self, policy: Policy):
        self.policy = policy
        self.read_files: set[str] = set()
        self.tools: list[tuple[str, bool]] = []
        self.last_change_idx = -1
        self.last_verify_idx = -1
        self.edited: set[str] = set()
        self.change_results: list[str] = []

    def seed(self, text: str):
        """Files whose code was already put in front of the model (RAG cards, @attachments, editor context)."""
        for f in _FILE_IN_OBS.findall(text or ""):
            self.read_files.add(f)

    @staticmethod
    def _committed_change(tool: str, obs: str, mutated: bool) -> bool:
        if not mutated or tool not in WRITE_TOOLS:
            return False
        # A successful ToolResult alone is not enough: require the workspace's
        # explicit commit receipt and at least one affected path.
        return bool(re.search(r"committed \(\d+ changed lines in \[(?!\])", obs, re.I))

    def note(self, tool: str, args: dict, ok: bool, obs: str, mutated: bool = False):
        idx = len(self.tools)
        self.tools.append((tool, ok))
        if not ok:
            return
        if tool == "read_symbol":
            m = re.match(r"# (\S+?):\d+-\d+", obs)
            if m:
                self.read_files.add(m.group(1))
        elif tool in {"read_file", "read_notebook"}:
            self.read_files.add(str(args.get("path", "")).replace("\\", "/"))
        elif tool == "retrieve":
            self.seed(obs)
        if self._committed_change(tool, obs, mutated):
            self.last_change_idx = idx
            self.last_verify_idx = -1
            self.change_results.append(f"{tool}: {obs.splitlines()[0][:180]}")
            for f in re.findall(r"in \[([^\]]+)\]", obs):
                self.edited.update(x.strip(" '\"") for x in f.split(",") if x.strip())
            # Shell/Python-created files are adopted by the workspace but are not
            # model-directed typed edits; they do not satisfy this task's write receipt.
            self.read_files.update(self.edited)
        elif tool in VERIFY_TOOLS and self.last_change_idx >= 0:
            # Only successful verifier results count. A failed test run, timeout,
            # skipped suite, or mere command invocation cannot unlock completion.
            if tool == "run_tests" and "PASSED" not in obs.upper():
                return
            self.last_verify_idx = idx

    def unread(self, files) -> list[str]:
        return [f for f in files if f not in self.read_files and f not in self.edited]

    def _have(self, kind: str) -> bool:
        used = {t for t, ok in self.tools if ok}
        if kind == "read":
            return bool(self.read_files)
        if kind == "map":
            return bool(used & MAP_TOOLS)
        if kind == "callers":
            return bool(used & CALLER_TOOLS)
        if kind == "reproduce":
            return bool(used & RUN_TOOLS)
        if kind == "probe":
            return any(t == "python_eval" and ok for t, ok in self.tools)
        if kind == "change":
            return self.last_change_idx >= 0
        if kind == "verify":
            return self.last_change_idx >= 0 and self.last_verify_idx > self.last_change_idx
        return True

    LABEL = {"read": "target source read", "callers": "callers/impact checked", "verify": "successful verification after the latest change",
             "change": "requested file change committed", "reproduce": "problem reproduced", "map": "repo oriented", "probe": "real values probed"}
    TODO = {"read": "read the target file/cell completely before changing it",
            "callers": "find_callers or impact on the target where applicable",
            "change": "perform the requested edit/create operation and obtain a committed workspace result",
            "verify": "run tests or an applicable verifier after the latest committed change",
            "reproduce": "run tests or a probe to establish the failure",
            "map": "orient with repo_map or search_code", "probe": "python_eval with real inputs"}

    def assess(self) -> tuple[list[str], list[str]]:
        have, miss = [], []
        for k in self.policy.needs:
            (have if self._have(k) else miss).append(k)
        return have, miss

    def plan(self) -> list[dict]:
        """Machine-derived plan items; statuses come only from successful tool receipts."""
        items = []
        for key in self.policy.needs:
            items.append({"id": key, "description": self.TODO.get(key, key),
                          "status": "completed" if self._have(key) else "pending",
                          "required": key in {"read", "change", "verify"}})
        return items

    def block(self) -> str:
        have, miss = self.assess()
        rows = [f"# EXECUTION PLAN / TODO (task type: {self.policy.name})"]
        if self.policy.readonly:
            return (f"# EXECUTION PLAN / TODO (task type: {self.policy.name})\\n"
                    "# EVIDENCE STATUS\\nRead-only; no file change is required.")
        for item in self.plan():
            mark = "x" if item["status"] == "completed" else " "
            required = "required" if item["required"] else "recommended"
            rows.append(f"- [{mark}] {item['description']} ({required})")
        rows.append("# EVIDENCE STATUS")
        if have:
            rows.append("have: " + ", ".join(self.LABEL[k] for k in have))
        if miss:
            rows.append("missing -> next: " + "; ".join(f"{self.LABEL[k]} ({self.TODO[k]})" for k in miss))
        else:
            rows.append("all required evidence gathered")
        rows.append("Completion is blocked until every required item is backed by successful tool results; a model statement is not evidence.")
        return "\n".join(rows)

    def compact_block(self) -> str:
        """Minimal actionable plan state for prompts with very little context headroom."""
        if self.policy.readonly:
            pending = [item["id"] for item in self.plan() if item["required"] and item["status"] != "completed"]
            detail = "read-only guidance: " + ", ".join(pending) if pending else "read-only; no file changes required"
            return "# EVIDENCE STATUS (compact)\n" + detail
        pending = [item["id"] for item in self.plan() if item["required"] and item["status"] != "completed"]
        done = [item["id"] for item in self.plan() if item["required"] and item["status"] == "completed"]
        rows = ["# TASK TODO"]
        if done:
            rows.append("done: " + ", ".join(done))
        if pending:
            rows.append("required next: " + ", ".join(pending))
        else:
            rows.append("all required steps have successful receipts")
        return "\n".join(rows)

    def finish_gate(self) -> str:
        """Block completion only on requirements declared by this task's policy."""
        if self.policy.readonly:
            return ""
        required = [key for key in self.policy.needs if key in {"read", "change", "verify"}]
        missing = [key for key in required if not self._have(key)]
        if not missing:
            return ""
        details = "; ".join(f"{self.LABEL[k]}: {self.TODO[k]}" for k in missing)
        if "change" in missing:
            return "NOT COMPLETE: no requested file change has been successfully committed. " + details + ". Perform the actual edit/create operation; do not describe an edit as completed."
        if "read" in missing:
            return "NOT COMPLETE: the target source has not been read. " + details + ". Read the actual target before changing it."
        return "NOT COMPLETE: the latest committed change has no successful verification after it. " + details + ". Repair any failures, then run the relevant tests/verifier. Do not claim completion."

property 
