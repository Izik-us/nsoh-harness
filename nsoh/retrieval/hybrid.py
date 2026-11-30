"""Hybrid symbol retrieval: BM25 over identifier-aware docs (+ optional embeddings) fused with RRF."""
from __future__ import annotations

import json
import math
import re
import sqlite3

from ..index.store import Index
from ..util import split_ident
from .bm25 import BM25

STOP = set("the a an and or of to in for on with by is are be that this it as at from into new add make fix update "
           "change use using should must not do does when then so if else file code function method class".split())


def query_tokens(text: str) -> list[str]:
    toks: list[str] = []
    for w in re.findall(r"[A-Za-z_][A-Za-z0-9_\.]*", text):
        for part in w.split("."):
            toks += [t for t in split_ident(part) if t not in STOP and len(t) > 1]
    return toks


def symbol_doc(s) -> list[str]:
    t: list[str] = []
    t += split_ident(s.name) * 3
    t += split_ident(s.qualname)
    t += split_ident(s.file.replace(".py", ""))
    t += [w for w in query_tokens(s.doc)]
    t += [x for p in s.params for x in split_ident(p["name"])]
    t += [x for r in s.refs[:40] for x in split_ident(r.split(".")[-1])]
    return t


class Searcher:
    def __init__(self, index: Index, llm=None, use_embeddings: bool = False, db_path=None):
        self.index, self.llm, self.use_emb = index, llm, use_embeddings
        self.db = sqlite3.connect(str(db_path)) if (db_path and use_embeddings) else None
        if self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS emb(id TEXT PRIMARY KEY, sha TEXT, vec TEXT)")
        self.refresh()

    def refresh(self):
        self.syms = {i: s for i, s in self.index.symbols.items() if s.kind != "module"}
        self.bm25 = BM25({i: symbol_doc(s) for i, s in self.syms.items()})
        self._vecs: dict[str, list[float]] = {}
        if self.db and self.llm:
            self._ensure_embeddings()

    def _ensure_embeddings(self):
        have = {r[0]: r[1] for r in self.db.execute("SELECT id, sha FROM emb")}
        todo = [(i, s) for i, s in self.syms.items() if have.get(i) != s.body_hash and not s.is_test]
        for k in range(0, len(todo), 32):
            batch = todo[k:k + 32]
            vecs = self.llm.embed([f"{s.qualname}\n{s.signature}\n{s.doc}" for _, s in batch])
            if not vecs:
                return
            for (i, s), v in zip(batch, vecs):
                self.db.execute("INSERT OR REPLACE INTO emb VALUES(?,?,?)", (i, s.body_hash, json.dumps(v)))
        self.db.commit()
        self._vecs = {i: json.loads(v) for i, v in self.db.execute("SELECT id, vec FROM emb") if i in self.syms}

    def _dense(self, q: str, k: int) -> list[tuple[str, float]]:
        if not self._vecs or not self.llm:
            return []
        qv = (self.llm.embed([q]) or [None])[0]
        if not qv:
            return []
        qn = math.sqrt(sum(x * x for x in qv)) or 1.0
        out = []
        for i, v in self._vecs.items():
            out.append((i, sum(a * b for a, b in zip(qv, v)) / (qn * (math.sqrt(sum(x * x for x in v)) or 1.0))))
        return sorted(out, key=lambda kv: -kv[1])[:k]

    def query(self, text: str, k: int = 10, include_tests: bool = False) -> list[tuple[str, float]]:
        want_tests = include_tests or "test" in text.lower()
        sparse = self.bm25.search(query_tokens(text), k * 4)
        dense = self._dense(text, k * 4) if self.use_emb else []
        fused: dict[str, float] = {}
        for lst in (sparse, dense):
            for rank, (i, _) in enumerate(lst):
                fused[i] = fused.get(i, 0.0) + 1.0 / (60 + rank)
        res = [(i, sc) for i, sc in fused.items() if want_tests or not self.syms[i].is_test]
        return sorted(res, key=lambda kv: -kv[1])[:k]
