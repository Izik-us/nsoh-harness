"""Conversation session: what you asked, what the agent did, the reasoning graph, and every tool result IN FULL.

A session survives across messages (the agent no longer starts from a blank page each time) and across restarts
(`nsoh -c` / `/resume`). The model only ever sees a bounded digest of it; the full record stays on disk and is
available on demand through the `recall_step` tool and the `/expand` command."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path

from ..reasoning.got import ThoughtGraph
from ..utilities.textio import json_dumps, read_json, scrub, write_json, write_text

MAX_STORED = 200_000        # per-step cap on what is stored on disk (not what is shown)
EV_REF_CHARS = 8_000        # longer outputs already in the evidence store are kept there only (the log keeps a head + id)
EV_HEAD_CHARS = 2_000
STEP_LOG = ".steps.jsonl"   # steps live in an append-only log next to the session header


def _new_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


def _log_path(path: Path) -> Path:
    return path.with_name(path.stem + STEP_LOG)


def _read_log(path: Path) -> tuple[list[dict], bool]:
    """-> (steps, clean). A torn last line (crash mid-append) is skipped and reported as not clean."""
    try:
        raw = path.read_bytes()
    except OSError:
        return [], True
    out, clean = [], raw.endswith(b"\n") or not raw
    for line in raw.decode("utf-8", "replace").split("\n"):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            clean = False
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out, clean


def _first_sentence(t: str, n: int) -> str:
    t = " ".join(t.split())
    m = re.match(r"(.+?[.!?])(\s|$)", t)
    s = m.group(1) if m else t
    return s if len(s) <= n else s[:n].rstrip() + "…"


class Session:
    def __init__(self, path: Path | None = None, sid: str | None = None):
        self.id = sid or _new_id()
        self.path = Path(path) if path else None
        self.created = time.time()
        self.turns: list[dict] = []
        self.steps: list[dict] = []
        self.got: ThoughtGraph | None = None
        self.step_no = 0
        self.usage = {"calls": 0, "prompt_tokens": 0, "gen_tokens": 0}
        # Full-cell reads create short, persisted identity receipts. These let the
        # harness recover a missing selector without asking the model to remember it.
        self.notebook_refs: list[dict] = []
        self._logged = 0                # steps already in the append-only log
        self._rewrite_log = False       # set when stored steps were changed in place (compaction)

    # ------------------------------------------------------------ construction
    @classmethod
    def new(cls, state_dir: Path) -> "Session":
        d = Path(state_dir) / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        while True:                     # the id is reserved by creating its file exclusively: two sessions never share one
            s = cls(None)
            s.path = d / f"{s.id}.json"
            try:
                with open(s.path, "x", encoding="utf-8"):
                    pass
                return s
            except FileExistsError:
                continue

    @classmethod
    def load(cls, path: Path) -> "Session":
        d = read_json(path)
        if not isinstance(d, dict) or "id" not in d:
            raise ValueError(f"unreadable session file {path}")
        s = cls(path, d["id"])
        s.created, s.turns, s.steps, s.step_no = d.get("created", 0), d.get("turns", []), d.get("steps", []), d.get("step_no", 0)
        logged, clean = _read_log(_log_path(Path(path)))
        if logged:
            s._rewrite_log = bool(s.steps) or not clean     # legacy inline steps or a torn line: write a clean log once
            s.steps = list(s.steps) + logged
            s._logged = len(s.steps)
        s.step_no = max([s.step_no] + [x.get("n", 0) for x in s.steps if isinstance(x.get("n"), int)])
        raw_refs = d.get("notebook_refs", [])
        s.notebook_refs = [ref for ref in raw_refs if isinstance(ref, dict)
                           and isinstance(ref.get("path"), str)
                           and isinstance(ref.get("source_sha256"), str)
                           and isinstance(ref.get("index"), int)
                           and not isinstance(ref.get("index"), bool)
                           and (ref.get("receipt") is None or
                                isinstance(ref.get("receipt"), str) and len(ref["receipt"]) == 32)][:500] if isinstance(raw_refs, list) else []
        raw_usage = d.get("usage", {})
        if isinstance(raw_usage, dict):
            s.usage = {key: max(0, raw_usage.get(key, 0)) if isinstance(raw_usage.get(key, 0), int)
                       and not isinstance(raw_usage.get(key, 0), bool) else 0
                       for key in ("calls", "prompt_tokens", "gen_tokens")}
        if d.get("graph"):
            s.got = ThoughtGraph.from_json(d["graph"])
        # The sandbox is rebuilt from the repository on resume, so edits that were never applied (or saved) are gone.
        s.mark_edits("lost")
        return s

    @staticmethod
    def read(path: Path) -> dict | None:
        """The stored session as one plain dict (header plus every logged step), or None when unreadable."""
        d = read_json(path)
        if not isinstance(d, dict):
            return None
        steps_value = d.get("steps")
        steps = steps_value if isinstance(steps_value, list) else []
        log_steps = _read_log(_log_path(Path(path)))[0]
        log_steps = log_steps if isinstance(log_steps, list) else []
        return {**d, "steps": steps + log_steps}

    @staticmethod
    def list(state_dir: Path) -> list[dict]:
        out = []
        for f in sorted((Path(state_dir) / "sessions").glob("*.json"), reverse=True):
            try:
                d = read_json(f)
            except OSError:
                continue
            if not isinstance(d, dict):
                continue
            t = d.get("turns", [])
            try:
                with open(_log_path(f), "rb") as lf:
                    logged = sum(chunk.count(b"\n") for chunk in iter(lambda: lf.read(1 << 20), b""))
            except OSError:
                logged = 0
            out.append({"id": d.get("id", f.stem), "path": f, "turns": len(t), "steps": len(d.get("steps", [])) + logged,
                        "title": (t[0]["task"] if t else "(empty)"), "mtime": f.stat().st_mtime})
        return out

    @classmethod
    def resolve(cls, state_dir: Path, ref: str | None) -> "Session | None":
        items = cls.list(state_dir)
        items = [i for i in items if i["turns"]] or items
        if not items:
            return None
        if not ref or ref == "last":
            return cls.load(items[0]["path"])
        if ref.isdigit() and 1 <= int(ref) <= len(items):
            return cls.load(items[int(ref) - 1]["path"])
        for i in items:
            if i["id"].startswith(ref):
                return cls.load(i["path"])
        return None

    # ------------------------------------------------------------ recording
    def graph(self, goal: str) -> ThoughtGraph:
        if self.got is None:
            self.got = ThoughtGraph(goal)
        return self.got

    def begin_turn(self, task: str) -> dict:
        t = {"n": len(self.turns) + 1, "task": task, "ts": time.time(), "first_step": self.step_no + 1,
             "answer": "", "stopped": "", "secs": 0.0, "edits": []}
        self.turns.append(t)
        self.save()
        return t

    def end_turn(self, answer: str, stopped: str, secs: float, edits: list[str]):
        if self.turns:
            self.turns[-1].update(answer=answer, stopped=stopped, secs=round(secs, 1), edits=edits, last_step=self.step_no)
        self.save()

    def mark_edits(self, state: str) -> int:
        """Record what became of every turn's edits that have no outcome yet: "applied" (written to the repository),
        "lost" (the sandbox holding them was discarded) or "saved:<run id>" (kept as a pending patch). -> turns marked."""
        n = 0
        for t in self.turns:
            if isinstance(t, dict) and t.get("edits") and not t.get("edits_state"):
                t["edits_state"] = state
                n += 1
        return n

    @staticmethod
    def _edits_label(t: dict, short: bool) -> str:
        edits = ", ".join(t["edits"])
        state = str(t.get("edits_state") or "")
        if state == "applied":
            return f" [edited, applied to the repo: {edits}]" if short else f"\n    edits (applied to the repo): {edits}"
        if state == "lost":
            return (f" [edits DISCARDED, not in the repo or sandbox: {edits}]" if short
                    else f"\n    edits DISCARDED (never applied; not in the repo or the sandbox): {edits}")
        if state.startswith("saved:"):
            rid = state[6:]
            return (f" [edits not in the sandbox, saved as patch {rid}: {edits}]" if short
                    else f"\n    edits NOT in the sandbox (saved as pending patch {rid}; the user can /apply {rid}): {edits}")
        return f" [edited: {edits}]" if short else f"\n    edits: {edits}"

    def record_usage(self, prompt_tokens: int, gen_tokens: int):
        self.usage["calls"] += 1
        self.usage["prompt_tokens"] += max(0, prompt_tokens)
        self.usage["gen_tokens"] += max(0, gen_tokens)

    def record_step(self, st) -> None:
        ev = getattr(st, "ev", "") or ""
        obs, display = st.obs, st.display or ""
        if ev and max(len(obs), len(display)) > EV_REF_CHARS:      # the evidence store already holds the full text once
            obs = (obs[:EV_HEAD_CHARS] + f"\n…[{max(len(obs), len(display))} chars in total; the full output is stored once "
                   f"as evidence {ev}: recall_step(n={st.n})]")
            display = ""
        self.steps.append({"n": st.n, "turn": len(self.turns), "tool": st.tool, "args": st.args, "ok": st.ok,
                           "thought": st.thought, "secs": round(st.secs, 2),
                           "obs": scrub(obs[:MAX_STORED]), "display": scrub(display[:MAX_STORED]), "ev": ev})
        self.step_no = max(self.step_no, st.n)
        self._append_steps()

    def step(self, n: int) -> dict | None:
        return next((s for s in self.steps if s["n"] == n), None)

    def remember_notebook_cell(self, path: str, cell_ref: dict) -> str | None:
        """Issue an opaque, one-cell receipt after a complete source read."""
        if not isinstance(path, str) or not isinstance(cell_ref, dict):
            return None
        index = cell_ref.get("index")
        digest = cell_ref.get("source_sha256")
        cell_id = cell_ref.get("id")
        if (isinstance(index, bool) or not isinstance(index, int) or index < 0
                or not isinstance(digest, str) or len(digest) != 64):
            return None
        if cell_id is not None and not isinstance(cell_id, str):
            return None
        receipt = uuid.uuid4().hex
        ref = {"path": path, "index": index, "id": cell_id, "source_sha256": digest,
               "receipt": receipt, "step": self.step_no + 1, "ts": time.time()}
        self.notebook_refs = [old for old in self.notebook_refs
                              if not (old.get("path") == path and old.get("index") == index
                                      and old.get("id") == cell_id)]
        self.notebook_refs.append(ref)
        self.notebook_refs = self.notebook_refs[-500:]
        self.save()
        return receipt

    def resolve_notebook_receipt(self, path: str, receipt: str) -> tuple[dict | None, str]:
        """Resolve an opaque receipt only for the notebook path that issued it."""
        if (not isinstance(path, str) or not isinstance(receipt, str)
                or not re.fullmatch(r"[0-9a-f]{32}", receipt)):
            return None, "invalid notebook read receipt"
        matches = [ref for ref in self.notebook_refs
                   if ref.get("path") == path and ref.get("receipt") == receipt]
        if len(matches) != 1:
            return None, "notebook read receipt is unknown, expired, or belongs to another path; read the cell again"
        return dict(matches[0]), ""

    def invalidate_notebook_receipt(self, receipt: str) -> None:
        """Consume one read receipt after a stale-source rejection."""
        if isinstance(receipt, str):
            self.notebook_refs = [ref for ref in self.notebook_refs if ref.get("receipt") != receipt]
            self.save()

    def invalidate_notebook_cells(self, path: str) -> None:
        """Drop persisted cell identity receipts after a notebook has been edited."""
        if not isinstance(path, str):
            return
        normalized = path.replace("\\", "/")
        if normalized.startswith("./"):
            normalized = normalized[2:]
        self.notebook_refs = [
            ref for ref in self.notebook_refs
            if ref.get("path") != normalized
        ]
        self.save()

    def resolve_notebook_cell(self, path: str, expected_source: str) -> tuple[dict | None, str]:
        """Resolve a missing selector only from a previously read, exact cell identity."""
        if not isinstance(path, str) or not isinstance(expected_source, str):
            return None, "invalid notebook reference lookup"
        digest = hashlib.sha256(expected_source.encode("utf-8")).hexdigest()
        matches = [ref for ref in self.notebook_refs
                   if ref.get("path") == path and ref.get("source_sha256") == digest]
        selectors = {(ref.get("id"), ref.get("index")): ref for ref in matches}
        if len(selectors) == 1:
            return next(iter(selectors.values())), ""
        if len(selectors) > 1:
            return None, "multiple previously-read cells match this source; provide cell_id or cell_index"
        return None, "no previously-read full cell matches this source"

    # ------------------------------------------------------------ what the MODEL sees (bounded digest)
    def conversation_block(self, max_chars: int = 12000, exclude_current: bool = True) -> str:
        done = self.turns[:-1] if exclude_current else list(self.turns)
        done = [t for t in done if t.get("answer") or t.get("stopped")]
        if not done:
            return ""
        lines, recent = [], done[-2:]
        for t in done[:-2]:
            e = self._edits_label(t, True) if t.get("edits") else ""
            lines.append(f"[{t['n']}] asked: {_first_sentence(t['task'], 110)} -> {_first_sentence(t.get('answer', ''), 150)}{e}")
        for t in recent:
            e = self._edits_label(t, False) if t.get("edits") else ""
            lines.append(f"[{t['n']}] you asked: {_first_sentence(t['task'], 300)}\n    outcome ({t.get('stopped') or 'final'}, steps {t.get('first_step')}-{t.get('last_step', '?')}): "
                         f"{' '.join(t.get('answer', '').split())[:520]}{e}")
        txt = "# CONVERSATION SO FAR (full step output: recall_step(n))\n" + "\n".join(lines)
        if len(txt) > max_chars:                                  # drop oldest digests first
            head = txt.split("\n", 1)[0]
            body = lines
            while body and len(head) + 1 + sum(len(x) + 1 for x in body) > max_chars:
                body = body[1:]
            txt = head + "\n" + "\n".join(body)
        return txt

    # ------------------------------------------------------------ housekeeping
    def compact(self, keep_turns: int = 2, store=None) -> dict:
        """Shrink old bulky step output in THIS file, but never destroy it: the full text is archived in the evidence
        store first (if one is given) and the step keeps the id, so recall_step can still return all of it."""
        cutoff = self.turns[-keep_turns]["first_step"] if len(self.turns) > keep_turns else 0
        freed = archived = 0
        for s in self.steps:
            if s["n"] < cutoff and len(s["obs"]) > 400 and "[compacted" not in s["obs"]:
                full = s["display"] or s["obs"]
                if store is not None:
                    s["ev"] = s.get("ev") or store.put("step", f"session {self.id} step {s['n']} {s['tool']}", full)
                    archived += 1
                    tag = f"\n…[compacted; full output archived as {s['ev']}: recall_step({s['n']})]"
                else:
                    tag = "\n…[compacted: no archive was available, the rest of this output was dropped]"
                freed += len(s["obs"]) + len(s["display"]) - 400
                s["obs"], s["display"] = s["obs"][:400] + tag, ""
                self._rewrite_log = True
        self.save()
        return {"freed_chars": freed, "turns": len(self.turns), "archived": archived}

    def save(self):
        """Write the (small) header; steps go to the append-only log, so saving never rewrites the whole history."""
        if not self.path:
            return
        self._append_steps()
        write_json(self.path, {"id": self.id, "created": self.created, "turns": self.turns, "steps": [],
                               "step_no": self.step_no, "graph": self.got.to_json() if self.got else None,
                               "usage": self.usage, "notebook_refs": self.notebook_refs})

    def _append_steps(self):
        if not self.path:
            return
        log = _log_path(self.path)
        if self._rewrite_log or self._logged > len(self.steps):
            write_text(log, "".join(json_dumps(x) + "\n" for x in self.steps))
            self._logged, self._rewrite_log = len(self.steps), False
            return
        new = self.steps[self._logged:]
        if not new:
            return
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as f:
            f.write("".join(json_dumps(x) + "\n" for x in new).encode("utf-8", "replace"))
        self._logged = len(self.steps)

    def discard_if_empty(self) -> bool:
        """Remove this session's files when it never got a turn (a REPL opened and closed saves nothing)."""
        if self.turns or self.steps or not self.path:
            return False
        for f in (self.path, _log_path(self.path)):
            try:
                f.unlink()
            except OSError:
                pass
        return True

    def to_markdown(self) -> str:
        out = [f"# NSOH session {self.id}", ""]
        for t in self.turns:
            out += [f"## Turn {t['n']}: {t['task']}", ""]
            for s in self.steps:
                if s["turn"] == t["n"]:
                    args = json.dumps(s["args"], ensure_ascii=False)
                    out += [f"**step {s['n']}** `{s['tool']}` {args} — {'ok' if s['ok'] else 'FAILED'} ({s['secs']}s)"]
                    if s["thought"]:
                        out += [f"> {s['thought']}"]
                    out += ["```", s["display"] or s["obs"], "```", ""]
            out += [f"**Answer** ({t.get('stopped') or 'final'}, {t.get('secs', 0)}s):", "", t.get("answer", ""), ""]
        return "\n".join(out)
