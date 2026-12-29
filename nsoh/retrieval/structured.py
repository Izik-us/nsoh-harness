"""Structured RAG: retrieval over TYPED structure (symbols, call graph, tests, communities), not text chunks.

A retrieval *plan* (typed sub-queries) is executed against the index; results are symbol cards with provenance.
Global questions use graph communities (label propagation over the call graph) instead of chunk similarity.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from ..utilities.util import est_tokens, split_ident

PLAN_SCHEMA = {
    "type": "object", "required": ["queries"],
    "properties": {
        "symbols": {"type": "array", "maxItems": 6, "items": {"type": "string"}},
        "queries": {"type": "array", "maxItems": 3, "items": {"type": "string"}},
        "expand": {"type": "array", "maxItems": 4, "items": {
            "type": "object", "required": ["symbol", "rel"],
            "properties": {"symbol": {"type": "string"},
                           "rel": {"type": "string", "enum": ["callers", "callees", "tests", "siblings"]}}}},
    },
}
PLAN_SYSTEM = ("Turn the task into a typed retrieval plan for a code index. symbols: exact identifiers named in the task. "
               "queries: 1-3 short keyword queries. expand: graph expansions (callers/callees/tests/siblings) from a symbol. JSON only.")


@dataclass
class SymbolCard:
    id: str
    signature: str
    doc: str
    file: str
    lines: tuple
    callers: int
    callees: int
    tests: list = field(default_factory=list)

    def render(self) -> str:
        t = f" · tests: {', '.join(self.tests[:2])}" if self.tests else ""
        d = f'\n    "{self.doc[:100]}"' if self.doc else ""
        return f"{self.file}:{self.lines[0]}-{self.lines[1]} [{self.id.split('::')[-1]}] {self.signature[:130]}{d}\n    called by {self.callers} · calls {self.callees}{t}"


class StructuredRAG:
    def __init__(self, index, graph, searcher):
        self.idx, self.g, self.search = index, graph, searcher
        self._comm: list[dict] | None = None

    def card(self, sid: str, with_tests: bool = False) -> SymbolCard:
        s = self.idx.symbols[sid]
        return SymbolCard(sid, s.signature, s.doc, s.file, (s.lineno, s.end_lineno), len(self.g.callers(sid)),
                          len(self.g.callees(sid)), self.g.tests_for([sid])[:2] if with_tests else [])

    # ---- planning -----------------------------------------------------------
    def default_plan(self, task: str) -> dict:
        idents = [w for w in re.findall(r"[A-Za-z_][A-Za-z0-9_\.]{3,}", task) if self.idx.find(w)]
        return {"symbols": idents[:6], "queries": [task[:200]], "expand": []}

    def plan(self, llm, task: str) -> dict:
        res = llm.chat([{"role": "system", "content": PLAN_SYSTEM}, {"role": "user", "content": task}],
                       schema=PLAN_SCHEMA, temperature=0.1, max_tokens=2048, purpose="rag-plan")
        if res.ok and isinstance(res.data, dict):
            return {"symbols": res.data.get("symbols", []), "queries": res.data.get("queries", []) or [task[:200]],
                    "expand": res.data.get("expand", [])}
        return self.default_plan(task)

    # ---- execution ------------------------------------------------------------
    def execute(self, plan: dict, budget: int = 1200) -> tuple[str, list[str]]:
        ids: list[str] = []
        for name in plan.get("symbols", []):          # every model-named symbol is grounded against the index
            h = self.idx.find(str(name))
            if h:
                ids.append(h[0].id)
        for q in plan.get("queries", []):
            ids += [i for i, _ in self.search.query(str(q), 4)]
        for ex in plan.get("expand", []):
            h = self.idx.find(str(ex.get("symbol", "")))
            if not h:
                continue
            sid, rel = h[0].id, ex.get("rel")
            if rel == "callers":
                ids += sorted(self.g.callers(sid))[:5]
            elif rel == "callees":
                ids += sorted(self.g.callees(sid))[:5]
            elif rel == "siblings":
                ids += [c.id for c in self.idx.children(h[0].parent)][:6] if h[0].parent else []
            elif rel == "tests":
                files = self.g.tests_for([sid])[:3]          # test functions (cards), not discarded module ids
                hits = [i for i in self.g.impact([sid], depth=6) if i in self.idx.symbols and self.idx.symbols[i].is_test
                        and self.idx.symbols[i].kind in ("function", "method") and self.idx.symbols[i].file in files]
                ids += sorted(hits, key=lambda i: (files.index(self.idx.symbols[i].file), i))[:5]
        seen, out, used = set(), [], 0
        for i in ids:
            if i in seen or i not in self.idx.symbols or self.idx.symbols[i].kind == "module":
                continue
            seen.add(i)
            txt = self.card(i).render()
            if used + est_tokens(txt) > budget:
                break
            out.append(txt)
            used += est_tokens(txt)
        return "\n".join(out), [i for i in ids if i in seen]

    # ---- GraphRAG-style global view ----------------------------------------------
    def communities(self) -> list[dict]:
        if self._comm is not None:
            return self._comm
        idx, g = self.idx, self.g
        nodes = [i for i, s in idx.symbols.items() if s.kind in ("class", "function", "method") and not s.is_test]
        ns = set(nodes)
        nbr = {n: [t for t in (set(g.out.get(n, ())) | set(g.inn.get(n, ()))) if t in ns] for n in nodes}
        label = {n: idx.symbols[n].file for n in nodes}          # start from files, let call edges merge tight clusters
        for _ in range(6):
            for n in sorted(nodes):
                cnt = Counter(label[t] for t in nbr[n])
                cnt[label[n]] += 1
                label[n] = max(cnt.items(), key=lambda kv: (kv[1], kv[0]))[0]
        rank = g.pagerank()
        groups: dict[str, list[str]] = {}
        for n, l in label.items():
            groups.setdefault(l, []).append(n)
        comms = []
        for l, mem in groups.items():
            files = sorted({idx.symbols[m].file for m in mem})
            top = sorted(mem, key=lambda m: -rank.get(m, 0))[:4]
            toks = set(x for m in mem for x in split_ident(idx.symbols[m].qualname)) | set(x for f in files for x in split_ident(f))
            comms.append({"label": l, "files": files, "size": len(mem), "top": top, "tokens": toks})
        self._comm = sorted(comms, key=lambda c: -c["size"])
        return self._comm

    def overview(self, query: str, k: int = 3) -> str:
        q = set(x for w in re.findall(r"[A-Za-z_]+", query) for x in split_ident(w) if len(x) > 2)
        scored = sorted(((len(q & c["tokens"]) / (1 + 0.02 * c["size"]), c) for c in self.communities()), key=lambda t: -t[0])
        lines = []
        for sc, c in scored[:k]:
            if sc <= 0:
                continue
            names = ", ".join(self.idx.symbols[t].qualname for t in c["top"])
            lines.append(f"[cluster {c['label']}] {c['size']} symbols in {len(c['files'])} file(s): {', '.join(c['files'][:3])}\n    key symbols: {names}")
        return "\n".join(lines) or "no matching cluster"
