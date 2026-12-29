"""Token-budgeted repository skeleton, ranked by (optionally personalized) PageRank."""
from __future__ import annotations

from ..utilities.util import est_tokens
from .graph import CodeGraph


def render_repo_map(graph: CodeGraph, budget: int, focus: list[str] | None = None, summaries: dict | None = None) -> str:
    idx = graph.index
    pers = {f: 1.0 for f in (focus or [])}
    for f in list(pers):  # focus on a symbol also focuses its file's neighbours
        pers.update({n: 0.5 for n in list(graph.out.get(f, ())) + list(graph.inn.get(f, ())) if n in idx.symbols})
    rank = graph.pagerank(pers or None)
    cands = sorted(((r, sid) for sid, r in rank.items() if idx.symbols[sid].kind in ("class", "function", "method")
                    and (idx.symbols[sid].is_public or sid in pers)), reverse=True)
    chosen: dict[str, list] = {}
    used = 0
    for _, sid in cands:
        s = idx.symbols[sid]
        line = ("    " if s.kind == "method" else "  ") + (s.signature[:150]) + (f"  # {s.doc[:70]}" if s.doc else "")
        cost = est_tokens(line) + (0 if s.file in chosen else est_tokens(s.file) + 2)
        if used + cost > budget:
            if used > budget * 0.97:
                break
            continue
        chosen.setdefault(s.file, []).append(s)
        used += cost
    order = sorted(chosen, key=lambda f: -sum(rank.get(s.id, 0) for s in chosen[f]))
    out = []
    for f in order:
        summ = (summaries or {}).get(f)
        out.append(f"{f}" + (f"  — {summ}" if summ else ""))
        for s in sorted(chosen[f], key=lambda x: x.lineno):
            out.append(("    " if s.kind == "method" else "  ") + s.signature[:150] + (f"  # {s.doc[:70]}" if s.doc else ""))
    return "\n".join(out)
