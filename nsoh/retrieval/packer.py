"""Budgeted context packer: turns (goal, targets) into the ONLY context the model ever sees."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..core.apcm import window_source
from ..index.graph import CodeGraph
from ..index.repomap import render_repo_map
from ..utilities.config import map_limit, pack_limit
from ..utilities.util import est_tokens


def _whole(items: list[str], budget_chars: int, sep: str = "\n", what: str = "item") -> str:
    """Keep whole items (lines or code blocks) up to the budget; never cut inside one. Says how many were left out."""
    out, used = [], 0
    for i, item in enumerate(items):
        cost = len(item) + (len(sep) if out else 0)
        if used + cost > budget_chars:
            rest = len(items) - i
            return sep.join(out + [f"[{rest} more {what}(s) omitted to fit the context budget]"])
        out.append(item)
        used += cost
    return sep.join(out)


@dataclass
class ContextPack:
    text: str
    tokens: int
    sections: dict = field(default_factory=dict)
    overflow: bool = False
    warnings: list = field(default_factory=list)
    files: set = field(default_factory=set)       # files whose code is shown (candidates for editing)
    manifest: list = field(default_factory=list)  # what is NOT fully shown (windowed / skeleton) and how to get it


class Packer:
    def __init__(self, graph: CodeGraph, cfg, constitution, summaries: dict | None = None):
        self.g, self.idx, self.cfg, self.con, self.summ = graph, graph.index, cfg, constitution, summaries or {}

    def _block(self, sym, src: str | None = None, tag: str = "CODE") -> str:
        src = src if src is not None else self.idx.source(sym)
        return f"## {tag} {sym.file}:{sym.lineno}-{sym.end_lineno}  [{sym.qualname}]\n```python\n{src}\n```"

    def _skeleton(self, sym) -> str:
        lines = [sym.signature + ":", f'    """{sym.doc}"""' if sym.doc else ""]
        for m in sorted(self.idx.children(sym.id), key=lambda x: x.lineno):
            lines.append(f"    {m.signature}  # L{m.lineno}-{m.end_lineno}")
        return "\n".join(l for l in lines if l)

    def build(self, goal: str, target_ids: list[str], widen: int = 0, extra_ids: list[str] | None = None,
              lessons: list[str] | None = None) -> ContextPack:
        B = pack_limit(self.cfg)                  # never more than the window minus the reply and fixed overhead
        sec: dict[str, str] = {}
        warnings: list[str] = []
        manifest: list[str] = []
        files: set[str] = set()
        targets = [self.idx.symbols[t] for t in target_ids if t in self.idx.symbols]

        if self.con.invariants or self.con.notes:
            sec["rules"] = "# PROJECT RULES\n" + _whole([f"- {r}" for r in self.con.invariants + self.con.notes], int(B * 0.08 * 3.4), what="rule")
        if lessons:
            sec["lessons"] = "# LESSONS FROM PRIOR ATTEMPTS\n" + _whole([f"- {l}" for l in lessons], int(B * 0.07 * 3.4), what="lesson")

        used = sum(est_tokens(v) for v in sec.values())
        t_budget = int(B * (0.50 if widen else 0.40))
        per = max(300, t_budget // max(1, len(targets)))
        blocks, overflow = [], False
        for s in targets:
            src = self.idx.source(s)
            files.add(s.file)
            if est_tokens(src) > per:
                if s.kind == "class":
                    blocks.append(self._block(s, self._skeleton(s), "CLASS SKELETON (methods are separate targets)"))
                    warnings.append(f"{s.qualname} is too large to show; pick one of its methods")
                    manifest.append(f"{s.qualname}: class shown as a skeleton; each method is a separate target")
                else:
                    txt, info = window_source(src, per, goal, "")  # no agent tools here: unaddressed markers
                    blocks.append(self._block(s, txt, f"CODE (WINDOW: {info['shown']} of {info['total']} lines, relevance-selected; "
                                                      "every elided range is marked and addressable)"))
                    manifest.append(f"{s.qualname}: {info['shown']} of {info['total']} lines shown; elided ranges {info['elided']} "
                                    "(elided lines cannot be fetched in this mode: edit only lines that are shown)")
                overflow = True
            else:
                blocks.append(self._block(s, src, "TARGET"))
        if blocks:
            sec["targets"] = "\n\n".join(blocks)

        # requested-by-model extras (resolved symbolically), then callees / callers
        extra = [self.idx.symbols[e] for e in (extra_ids or []) if e in self.idx.symbols]
        rank = self.g.pagerank({t: 1.0 for t in target_ids}) if targets else {}
        callees = sorted({c for t in target_ids for c in self.g.callees(t)
                          if c in self.idx.symbols and self.idx.symbols[c].kind in ("function", "method", "class")
                          and not self.idx.symbols[c].is_test}, key=lambda c: -rank.get(c, 0))[:10]
        callers = sorted({c for t in target_ids for c in self.g.callers(t)
                          if c in self.idx.symbols and self.idx.symbols[c].kind in ("function", "method")
                          and not self.idx.symbols[c].is_test and c not in target_ids}, key=lambda c: -rank.get(c, 0))[:8]
        room = int(B * (0.30 if widen else 0.20))
        parts = []
        for s in extra:
            src = self.idx.source(s)
            if est_tokens(src) < room // 2:
                parts.append(self._block(s, src, "REQUESTED"))
                files.add(s.file)
                room -= est_tokens(src)
        for i, cid in enumerate(callees):
            s = self.idx.symbols[cid]
            if widen >= 1 and i < 3 and est_tokens(self.idx.source(s)) < room // 2:
                src = self.idx.source(s)
                parts.append(self._block(s, src, "CALLEE"))
                files.add(s.file)
                room -= est_tokens(src)
            else:
                parts.append(f"- calls {s.file}:{s.lineno} {s.signature[:140]}" + (f"  # {s.doc[:60]}" if s.doc else ""))
        for i, cid in enumerate(callers):
            s = self.idx.symbols[cid]
            if widen >= 2 and i < 2 and est_tokens(self.idx.source(s)) < room // 2:
                parts.append(self._block(s, None, "CALLER"))
                files.add(s.file)
            else:
                parts.append(f"- called by {s.file}:{s.lineno} {s.qualname}")
        if parts:
            sec["neighbors"] = "# NEIGHBORS\n" + _whole(parts, int(B * (0.35 if widen else 0.22) * 3.4), what="neighbor block")

        # enclosing-class context for method targets: sibling signatures so the model knows the local API
        cls_ids = {s.parent for s in targets if s.kind == "method" and s.parent in self.idx.symbols}
        if cls_ids:
            skel = []
            for cid in sorted(cls_ids):
                c = self.idx.symbols[cid]
                sib = [m for m in sorted(self.idx.children(cid), key=lambda x: x.lineno) if m.id not in target_ids][:14]
                skel.append(f"{c.file}:{c.lineno}  {c.signature}\n" + "\n".join(f"    {m.signature[:120]}  # L{m.lineno}" for m in sib))
            sec["class"] = "# ENCLOSING CLASS (sibling methods)\n" + _whole(skel, int(B * 0.10 * 3.4), "\n\n", "class skeleton")

        # homonym warnings: same name defined in several places (e.g. legacy vs canonical)
        notes = []
        for s in targets + extra:
            hs = [h for h in self.idx.homonyms(s.name, ("method",) if s.kind == "method" else ("class", "function")) if h.id != s.id]
            if s.kind == "method" and len(hs) > 4:
                hs = []   # ubiquitous names (forward, __init__...) are not worth a warning
            if hs:
                notes.append(f"`{s.name}` is also defined in: {', '.join(h.file for h in hs[:4])}. You are editing {s.file}.")
        if notes:
            sec["homonyms"] = "# DISAMBIGUATION\n" + "\n".join(notes)

        tests = self.g.tests_for(target_ids)[:4]
        if tests:
            sec["tests"] = "# IMPACTED TESTS (run after your edit)\n" + "\n".join(f"- {t}" for t in tests)

        used = sum(est_tokens(v) for v in sec.values())
        remain = max(0, B - used)
        if remain > 250:
            sec["map"] = "# CODE MAP (skeleton, ranked)\n" + render_repo_map(self.g, min(remain - 40, map_limit(self.cfg)), target_ids, self.summ)
        order = ["rules", "lessons", "homonyms", "targets", "manifest", "class", "neighbors", "tests", "map"]
        # Over budget: drop whole optional sections (least important first) instead of cutting inside code.
        for name in ("map", "neighbors", "class", "tests", "lessons", "homonyms", "rules"):
            if sum(est_tokens(v) for v in sec.values()) + (est_tokens("\n".join(manifest)) + 20 if manifest else 0) <= B:
                break
            if name in sec:
                del sec[name]
                manifest.append(f"{name}: section omitted to fit the context budget")
                if name in ("neighbors", "class"):
                    overflow = True
        if manifest:
            sec["manifest"] = "# CONTEXT MANIFEST (code you are NOT seeing in full)\n" + "\n".join(f"- {m}" for m in manifest)
        text = "\n\n".join(sec[k] for k in order if k in sec)
        if est_tokens(text) > B:
            warnings.append(f"context pack ({est_tokens(text)} tokens) exceeds its budget ({B}) even with optional sections removed")
        return ContextPack(text, est_tokens(text), {k: est_tokens(v) for k, v in sec.items()}, overflow, warnings, files, manifest)
