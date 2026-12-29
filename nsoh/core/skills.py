"""SkillLibrary: proven tool-call recipes distilled from VERIFIED turns (Voyager-style skill library, deterministic).

A recipe is the ordered list of tool calls (with argument SHAPES such as <symbol>, <path>, <keywords>) that led a turn to
a verified edit or a grounded answer. Recipes are retrieved by task similarity and shown to the model as
"PROVEN RECIPES". Learning is incremental (counters + new items); an old recipe is never rewritten by a summariser,
so nothing collapses (ACE's grow-and-refine principle). Stored in `.nsoh/skills.json`."""
from __future__ import annotations

import re
import time

from ..utilities.textio import read_json, write_json
from ..utilities.util import split_ident

SHAPES = {"symbol": "<symbol>", "focus": "<symbol>", "path": "<path>", "query": "<keywords>", "pattern": "<regex>", "paths": "<tests>",
          "code": "<python>", "command": "<cmd>", "edits": "<edits>", "content": "<text>", "question": "<q>", "note": "<note>"}
SKIP = {"final", "ask_user", "recall_step", "tool_help", "remember"}


def _toks(text: str) -> set[str]:
    return {t for t in split_ident(re.sub(r"[`\"']", " ", text)) if len(t) > 2}


class SkillLibrary:
    CAP = 60

    def __init__(self, path=None):
        self.path = path
        d = read_json(path, {}) if path else {}
        self.items: list[dict] = d.get("skills", []) if isinstance(d, dict) else []

    def save(self):
        if self.path:
            write_json(self.path, {"version": 1, "skills": self.items})

    @staticmethod
    def shape(tool: str, args: dict) -> str:
        bits = []
        for k, v in (args or {}).items():
            lit = v if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 10) else "…"
            bits.append(f"{k}={SHAPES.get(k) or lit}")
        return f"{tool}({', '.join(bits)})"

    def distill(self, task: str, policy: str, steps: list[dict], verified_edit: bool, final_ok: bool) -> dict | None:
        """steps: [{tool,args,ok}]. Only grounded successes are learned: a verified edit, or a finished read-only answer."""
        if not final_ok:
            return None
        good = [s for s in steps if s["ok"] and s["tool"] not in SKIP]
        if len(good) < 2 or (not verified_edit and not policy.startswith("explain")):
            return None
        seq: list[str] = []
        for s in good:
            sh = self.shape(s["tool"], s["args"])
            if not seq or seq[-1] != sh:
                seq.append(sh)
        seq = seq[:8]
        for it in self.items:
            if it["recipe"] == seq:
                it["wins"] += 1
                it["last"] = time.time()
                self.save()
                return it
        it = {"task": task[:160], "policy": policy, "recipe": seq, "wins": 1, "verified": verified_edit, "last": time.time()}
        self.items = (self.items + [it])[-self.CAP:]
        self.save()
        return it

    def recall(self, task: str, policy: str, k: int = 2) -> list[dict]:
        t = _toks(task)
        scored = []
        for it in self.items:
            o = _toks(it["task"])
            sim = len(t & o) / max(1, len(t | o))
            if it["policy"].split("+")[0] == policy.split("+")[0]:
                sim += 0.15
            if sim > 0.18:
                scored.append((sim + 0.02 * min(it["wins"], 5), it))
        return [it for _, it in sorted(scored, key=lambda x: -x[0])[:k]]

    def block(self, task: str, policy: str, budget_chars: int = 600) -> str:
        rows = ["# PROVEN RECIPES (tool sequences that worked on similar tasks here; adapt, do not copy blindly)"]
        used = len(rows[0])
        for it in self.recall(task, policy):
            line = f"- \"{it['task'][:70]}\" ({it['wins']}x): " + " -> ".join(it["recipe"])
            if used + len(line) > budget_chars:
                break
            rows.append(line)
            used += len(line)
        return "\n".join(rows) if len(rows) > 1 else ""
