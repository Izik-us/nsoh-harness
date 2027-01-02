"""Hybrid symbol retrieval: BM25 over identifier-aware docs (+ optional embeddings) fused with RRF."""
from __future__ import annotations

import json
import math
import re
import sqlite3

from ..index.store import Index
from ..utilities.util import split_ident
from .bm25 import BM25

STOP = set("the a an and or of to in for on with by is are be that this it as at from into new add make fix update "
           "change use using should must not do does when then so if else file code function method class".split())


def query_tokens(text: str) -> list[str]:
    toks: list[str] = []
    raw: list[str] = []
    for w in re.findall(r"[A-Za-z_][A-Za-z0-9_\.]*", text):
        for part in w.split("."):
            words = [t for t in split_ident(part) if len(t) > 1]
            raw += words
            toks += [t for t in words if t not in STOP]
    return toks or raw   # a goal made only of task words ("fix the update method") still searches


_TEST_WORD = re.compile(r"(?<![a-z])tests?(?![a-z])")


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
        assert self.db is not None
        assert self.llm is not None
        model = str(getattr(self.llm, "embed_model", "") or "")
        key = lambda s: f"{model}:{s.body_hash}" if model else s.body_hash   # cached vectors are per embedding model
        have = {r[0]: r[1] for r in self.db.execute("SELECT id, sha FROM emb")}
        todo = [(i, s) for i, s in self.syms.items() if have.get(i) != key(s) and not s.is_test]
        for k in range(0, len(todo), 32):
            batch = todo[k:k + 32]
            try:
                vecs = self.llm.embed([f"{s.qualname}\n{s.signature}\n{s.doc}" for _, s in batch])
            except Exception:
                vecs = None
            if not vecs or len(vecs) != len(batch):
                continue   # one failed batch does not disable dense retrieval; it is retried on the next refresh
            for (i, s), v in zip(batch, vecs):
                self.db.execute("INSERT OR REPLACE INTO emb VALUES(?,?,?)", (i, key(s), json.dumps(v)))
            self.db.commit()
        self._vecs = {i: json.loads(v) for i, v, sha in self.db.execute("SELECT id, vec, sha FROM emb")
                      if i in self.syms and sha == key(self.syms[i])}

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
        want_tests = include_tests or bool(_TEST_WORD.search(text.lower()))
        keep = lambda lst: [(i, sc) for i, sc in lst if want_tests or not self.syms[i].is_test]
        sparse = keep(self.bm25.search(query_tokens(text), len(self.syms) if not want_tests else k * 4))[:k * 4]
        dense = keep(self._dense(text, len(self._vecs)))[:k * 4] if self.use_emb else []
        fused: dict[str, float] = {}
        for lst in (sparse, dense):
            for rank, (i, _) in enumerate(lst):
                fused[i] = fused.get(i, 0.0) + 1.0 / (60 + rank)
        return sorted(fused.items(), key=lambda kv: -kv[1])[:k]

    def close(self):
        if self.db is not None:
            self.db.close()
