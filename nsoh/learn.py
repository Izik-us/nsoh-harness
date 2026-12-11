"""`nsoh learn`: the offline half of the self-improvement loop (no model calls, no training).

Mines every stored session (`.nsoh/sessions/*.json`, including those written by v0.3) and
  * replays each tool call into the ToolBook (which arguments worked, which errors recur),
  * distils verified turns / grounded answers into SkillLibrary recipes,
  * turns the most frequent, repeated tool pitfalls into durable semantic notes (once each) so they reach every prompt.
Everything is itemised and incremental (nothing is summarised away), and re-running it never double-counts a session."""
from __future__ import annotations

from pathlib import Path

from .apcm import classify_task
from .skills import SkillLibrary
from .session import Session
from .toolbook import ToolBook


def session_files(state_dir, limit: int = 50) -> list[Path]:
    d = Path(state_dir) / "sessions"
    return sorted(d.glob("*.json"), reverse=True)[:limit] if d.exists() else []


def bootstrap_toolbook(book: ToolBook, state_dir, limit: int = 30) -> int:
    """First launch of v0.4 on a repo that already has v0.3 sessions: learn from them straight away."""
    if book.stats:
        return 0
    n = 0
    for f in session_files(state_dir, limit):
        d = Session.read(f)
        if isinstance(d, dict):
            n += book.ingest_session(d)
    return n


def learn(cfg, mem=None, limit: int = 50) -> dict:
    sd = cfg.state_dir
    book, skills = ToolBook(sd / "toolbook.json"), SkillLibrary(sd / "skills.json")
    out = {"sessions": 0, "calls": 0, "skills": 0, "notes": 0, "pitfalls": []}
    for f in session_files(sd, limit):
        d = Session.read(f)
        if not isinstance(d, dict) or "id" not in d:
            continue
        first_time = str(d["id"]) not in book.ingested
        live_turns = int((book.marks.get(str(d["id"])) or {}).get("turn", 0) or 0)   # already distilled by the live agent
        calls = book.ingest_session(d)
        out["sessions"] += int(first_time)
        out["calls"] += calls
        if not first_time:
            continue
        for t in d.get("turns", []):
            if isinstance(t.get("n"), int) and t["n"] <= live_turns:
                continue
            steps = [s for s in d.get("steps", []) if s.get("turn") == t.get("n")]
            ok = bool(t.get("answer")) and t.get("stopped") in ("final", "")
            if skills.distill(t.get("task", ""), classify_task(t.get("task", "")).name,
                              [{"tool": s["tool"], "args": s.get("args") or {}, "ok": bool(s.get("ok"))} for s in steps],
                              bool(t.get("edits")), ok):
                out["skills"] += 1
    book.save()
    notes = {t for _, t in mem.semantic.all()} if mem is not None else set()
    for tool, t in sorted(book.stats.items()):
        for sig, n, tip in book.pitfalls(tool, 3)[:1]:
            out["pitfalls"].append((tool, n, sig, tip))
            if mem is not None and tip:
                text = f"TOOL LESSON ({tool}): {tip}"
                if text not in notes:
                    mem.semantic.add(text)
                    notes.add(text)
                    out["notes"] += 1
    return out
