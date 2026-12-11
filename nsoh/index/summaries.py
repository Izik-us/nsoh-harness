"""Hierarchical summaries (file -> package), cached by content hash. Optional; needs an LLM."""
from __future__ import annotations

import sqlite3

from .store import Index


class Summarizer:
    def __init__(self, index: Index, llm, db_path):
        self.index, self.llm = index, llm
        self.db = sqlite3.connect(str(db_path))
        self.db.execute("CREATE TABLE IF NOT EXISTS summ(key TEXT PRIMARY KEY, sha TEXT, text TEXT)")

    def close(self):
        self.db.close()

    def cached(self) -> dict[str, str]:
        out = {}
        for k, sha, t in self.db.execute("SELECT key, sha, text FROM summ"):
            fi = self.index.files.get(k)
            if fi and fi.sha == sha:
                out[k] = t
        return out

    def build(self, limit: int = 50) -> int:
        have, n = self.cached(), 0
        for f, fi in sorted(self.index.files.items(), key=lambda kv: -kv[1].loc):
            if f in have or fi.error or n >= limit or fi.loc < 15:
                continue
            sigs = "\n".join(s.signature[:110] for s in fi.symbols if s.kind != "module")[:3000]
            r = self.llm.chat([{"role": "system", "content": "Summarize a source file's role in <=25 words. Output only the sentence."},
                               {"role": "user", "content": f"{f}\n{sigs}"}], temperature=0.1, max_tokens=80)
            if r.ok and r.text.strip():
                self.db.execute("INSERT OR REPLACE INTO summ VALUES(?,?,?)", (f, fi.sha, r.text.strip()[:200]))
                n += 1
        self.db.commit()
        return n
