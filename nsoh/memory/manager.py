"""Tiered memory: working (fact ledger + thought graph) / episodic (attempts) / semantic (notes). One block builder.
The ledger is project-scoped and persisted (.nsoh/ledger.json), so what was learned in one message, session or restart
is available to the next — until the files it was learned from change."""
from __future__ import annotations

from ..utilities.util import clip
from .episodic import Episodic
from .ledger import FactLedger
from .semantic import SemanticMemory


class MemoryManager:
    def __init__(self, cfg):
        self.ledger = FactLedger(path=cfg.state_dir / "ledger.json")
        self.episodic = Episodic(cfg.state_dir / "episodes.db")
        self.semantic = SemanticMemory(cfg.state_dir / "semantic.db")

    def close(self):
        self.episodic.close()
        self.semantic.close()

    def block(self, task: str, targets=(), max_chars: int = 12000) -> str:
        parts = []
        rel = self.ledger.render(task, 10, int(max_chars * 0.35), kind="relation")
        if rel:
            parts.append("# LEARNED RELATIONSHIPS (remembered from earlier tool results; re-verify if unsure)\n" + rel)
        facts = self.ledger.render(task, 8, int(max_chars * 0.45), kind="fact")
        if facts:
            parts.append("# VERIFIED FACTS (from tool results, this and earlier turns)\n" + facts)
        notes = self.semantic.recall(task, 3)
        if notes:
            parts.append("# PROJECT NOTES\n" + "\n".join(f"- {n}" for n in notes))
        les = self.episodic.lessons(list(targets), 3) if targets else []
        if les:
            parts.append("# LESSONS FROM PRIOR ATTEMPTS\n" + "\n".join(f"- {l}" for l in les))
        return clip("\n\n".join(parts), max_chars)

    def tiers(self) -> dict:
        live = [f for f in self.ledger.facts if not f.stale]
        n_ep = self.episodic.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
        return {"working_facts": len([f for f in live if f.kind == "fact"]),
                "relations": len([f for f in live if f.kind == "relation"]),
                "stale_facts": len(self.ledger.facts) - len(live),
                "episodes": n_ep, "notes": len(self.semantic.all())}
