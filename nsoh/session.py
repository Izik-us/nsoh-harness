"""Conversation session: what you asked, what the agent did, the reasoning graph, and every tool result IN FULL.

A session survives across messages (the agent no longer starts from a blank page each time) and across restarts
(`nsoh -c` / `/resume`). The model only ever sees a bounded digest of it; the full record stays on disk and is
available on demand through the `recall_step` tool and the `/expand` command."""
from __future__ import annotations

import json
import hashlib
import re
import time
import uuid
from pathlib import Path

from .reasoning.got import ThoughtGraph
from .textio import read_json, scrub, write_json

MAX_STORED = 200_000        # per-step cap on what is stored on disk (not what is shown)


def _first_sentence(t: str, n: int) -> str:
    t = " ".join(t.split())
    m = re.match(r"(.+?[.!?])(\s|$)", t)
    s = m.group(1) if m else t
    return s if len(s) <= n else s[:n].rstrip() + "…"


class Session:
    def __init__(self, path: Path | None = None, sid: str | None = None):
        self.id = sid or time.strftime("%Y%m%d-%H%M%S")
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

    # ------------------------------------------------------------ construction
    @classmethod
    def new(cls, state_dir: Path) -> "Session":
        d = Path(state_dir) / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        s = cls(None)
        s.path = d / f"{s.id}.json"
        n = 1
        while s.path.exists():
            n += 1
            s.id = f"{time.strftime('%Y%m%d-%H%M%S')}-{n}"
            s.path = d / f"{s.id}.json"
        return s

    @classmethod
    def load(cls, path: Path) -> "Session":
        d = read_json(path)
        if not isinstance(d, dict) or "id" not in d:
            raise ValueError(f"unreadable session file {path}")
        s = cls(path, d["id"])
        s.created, s.turns, s.steps, s.step_no = d.get("created", 0), d.get("turns", []), d.get("steps", []), d.get("step_no", 0)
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
        return s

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
            out.append({"id": d.get("id", f.stem), "path": f, "turns": len(t), "steps": len(d.get("steps", [])),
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
        return t

    def end_turn(self, answer: str, stopped: str, secs: float, edits: list[str]):
        if self.turns:
            self.turns[-1].update(answer=answer, stopped=stopped, secs=round(secs, 1), edits=edits, last_step=self.step_no)
        self.save()

    def record_usage(self, prompt_tokens: int, gen_tokens: int):
        self.usage["calls"] += 1
        self.usage["prompt_tokens"] += max(0, prompt_tokens)
        self.usage["gen_tokens"] += max(0, gen_tokens)

    def record_step(self, st) -> None:
        self.steps.append({"n": st.n, "turn": len(self.turns), "tool": st.tool, "args": st.args, "ok": st.ok,
                           "thought": st.thought, "secs": round(st.secs, 2),
                           "obs": scrub(st.obs[:MAX_STORED]), "display": scrub((st.display or "")[:MAX_STORED]), "ev": getattr(st, "ev", "")})
        self.step_no = max(self.step_no, st.n)
        self.save()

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
            e = f" [edited: {', '.join(t['edits'])}]" if t.get("edits") else ""
            lines.append(f"[{t['n']}] asked: {_first_sentence(t['task'], 110)} -> {_first_sentence(t.get('answer', ''), 150)}{e}")
        for t in recent:
            e = f"\n    edits: {', '.join(t['edits'])}" if t.get("edits") else ""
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
        self.save()
        return {"freed_chars": freed, "turns": len(self.turns), "archived": archived}

    def save(self):
        if not self.path:
            return
        write_json(self.path, {"id": self.id, "created": self.created, "turns": self.turns, "steps": self.steps,
                               "step_no": self.step_no, "graph": self.got.to_json() if self.got else None,
                               "usage": self.usage, "notebook_refs": self.notebook_refs})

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
