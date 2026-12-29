"""Neuro-symbolic task decomposition: the model proposes, the index grounds (or rejects) every reference."""
from __future__ import annotations

from ..core.schemas import DECOMPOSE_SCHEMA
from ..index.repomap import render_repo_map
from ..llm.client import validate
from .prompts import decompose_messages
from .state import Subtask


class Decomposer:
    def __init__(self, cfg, llm, graph, searcher):
        self.cfg, self.llm, self.g, self.search = cfg, llm, graph, searcher
        self.idx = graph.index

    def candidates_text(self, ids: list[str]) -> str:
        return "\n".join(f"{i} — {self.idx.symbols[i].signature[:110]} — {self.idx.symbols[i].doc[:60]}" for i in ids)

    def ground(self, raw: dict, goal: str, n: int) -> Subtask:
        """Resolve model-named files/symbols against the index; drop hallucinations."""
        syms: list[str] = []
        for name in raw.get("symbols", []) or []:
            hit = self.idx.find(name)
            if len(hit) == 1:
                syms.append(hit[0].id)
            elif hit:  # ambiguous: take highest-ranked by retrieval for this subtask
                ranked = [i for i, _ in self.search.query(f"{name} {raw.get('goal', '')}", 20) if i in {h.id for h in hit}]
                syms.append(ranked[0] if ranked else hit[0].id)
        files = [f for f in (raw.get("files", []) or []) if f in self.idx.files]
        if not syms and not files:  # nothing grounded: retrieve for this subtask's own goal
            syms = [i for i, _ in self.search.query(f"{raw.get('title', '')} {raw.get('goal', goal)}", 3)]
        return Subtask(id=f"t{n}", title=str(raw.get("title", f"task {n}"))[:80], goal=str(raw.get("goal", goal)),
                       files=files, symbols=list(dict.fromkeys(syms)))

    def plan(self, goal: str) -> list[Subtask]:
        cands = [i for i, _ in self.search.query(goal, 20)]
        msgs = decompose_messages(goal, render_repo_map(self.g, 700, cands[:5]), self.candidates_text(cands[:15]))
        res = self.llm.chat(msgs, schema=DECOMPOSE_SCHEMA, temperature=0.1)
        if res.ok and not validate(res.data, DECOMPOSE_SCHEMA):
            subs = [self.ground(r, goal, n + 1) for n, r in enumerate(res.data["subtasks"][: self.cfg.max_subtasks])]
            if subs:
                return subs
        return [Subtask("t1", "whole task", goal, [], [])]   # deterministic fallback; localize will ground it

    def split(self, st: Subtask, target_ids: list[str]) -> list[Subtask]:
        """Deterministic split when a task overflows or keeps failing: one subtask per best-matching method/target."""
        out: list[Subtask] = []
        for tid in target_ids:
            s = self.idx.symbols.get(tid)
            if not s:
                continue
            if s.kind == "class":
                kids = [c for c in self.idx.children(tid) if c.kind == "method"]
                ranked = [i for i, _ in self.search.query(st.goal, 40) if i in {k.id for k in kids}][:3]
                for k in ranked:
                    out.append(Subtask(f"{st.id}.{len(out) + 1}", f"{st.title} · {self.idx.symbols[k].name}", st.goal, [], [k]))
            elif len(target_ids) > 1:
                out.append(Subtask(f"{st.id}.{len(out) + 1}", f"{st.title} · {s.name}", st.goal, [], [tid]))
        return out[: self.cfg.max_subtasks] if len(out) > 1 else []
