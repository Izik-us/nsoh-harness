"""Semantic memory: durable project notes/decisions (user- or agent-written), recalled by identifier-aware BM25."""
from __future__ import annotations

import sqlite3
import time

from ..retrieval.bm25 import BM25
from ..retrieval.hybrid import query_tokens


class SemanticMemory:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path))
        self.db.execute("CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, ts REAL, text TEXT)")

    def close(self):
        self.db.close()

    def add(self, text: str) -> int:
        cur = self.db.execute("INSERT INTO notes(ts,text) VALUES(?,?)", (time.time(), text.strip()[:600]))
        self.db.commit()
        return cur.lastrowid

    def all(self) -> list[tuple[int, str]]:
        return list(self.db.execute("SELECT id, text FROM notes ORDER BY id"))

    def forget(self, note_id: int):
        self.db.execute("DELETE FROM notes WHERE id=?", (note_id,))
        self.db.commit()

    def recall(self, query: str, k: int = 4) -> list[str]:
        rows = self.all()
        if not rows:
            return []
        bm = BM25({str(i): query_tokens(t) or [t] for i, t in rows})
        text = dict((str(i), t) for i, t in rows)
        return [text[i] for i, _ in bm.search(query_tokens(query), k)]
