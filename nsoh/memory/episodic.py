"""Episodic memory: what was tried, what failed, what worked. Prevents repeating dead-end patches."""
from __future__ import annotations

import json
import re
import sqlite3
import time

from ..util import sha1


def edit_hash(edits) -> str:
    return sha1(json.dumps([(e.file, e.search.strip(), e.replace.strip()) for e in edits]))


def error_sig(text: str) -> str:
    t = re.sub(r"0x[0-9a-f]+|\d+", "N", text.strip().split("\n")[0])
    t = re.sub(r"['\"][^'\"]{25,}['\"]", "'…'", t)
    return t[:140]


class Episodic:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path))
        self.db.execute("""CREATE TABLE IF NOT EXISTS attempts(
            id INTEGER PRIMARY KEY, ts REAL, goal TEXT, targets TEXT, ehash TEXT,
            verdict TEXT, esig TEXT, ok INTEGER, summary TEXT)""")

    def record(self, goal, targets, ehash, verdict, esig, ok, summary):
        self.db.execute("INSERT INTO attempts(ts,goal,targets,ehash,verdict,esig,ok,summary) VALUES(?,?,?,?,?,?,?,?)",
                        (time.time(), goal[:300], json.dumps(targets), ehash, verdict, esig[:200], int(ok), summary[:400]))
        self.db.commit()

    def seen_failed(self, ehash: str, goal: str) -> bool:
        r = self.db.execute("SELECT 1 FROM attempts WHERE ehash=? AND ok=0 AND goal=? LIMIT 1", (ehash, goal[:300])).fetchone()
        return bool(r)

    def lessons(self, targets: list[str], k: int = 3) -> list[str]:
        tset, out = set(targets), []
        rows = self.db.execute("SELECT targets, verdict, esig, ok, summary FROM attempts ORDER BY id DESC LIMIT 200").fetchall()
        for tg, verdict, esig, ok, summary in rows:
            if tset & set(json.loads(tg)):
                out.append(f"{'WORKED' if ok else 'FAILED at ' + verdict}: {summary}" + ("" if ok else f" -> {esig}"))
            if len(out) >= k:
                break
        return out
