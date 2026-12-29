from __future__ import annotations

from ..core.prompting import PIPE_RULES

SYSTEM = """You are a precise code-editing engine inside a verification harness. Your ONLY job is the TASK. You receive a TASK and a verified CONTEXT.
Reply with ONLY this JSON object:
{"analysis": "<=3 sentences", "confidence": 0.0-1.0, "needs": ["symbols/files you need but cannot see"], "edits": [{"file": "path", "search": "exact text", "replace": "new text"}]}
""" + PIPE_RULES

LOCALIZE_SYSTEM = """You pick which code symbols must be edited for a task. Choose 1-4 ids from the allowed list that you would
need to modify (not merely read). Choose ONLY ids that appear in the list, copied exactly. Do not explain beyond one sentence.
Reply with ONLY this JSON: {"rationale": "...", "targets": ["id", ...]}."""

DECOMPOSE_SYSTEM = """You split a software task into 1-5 small, independently verifiable subtasks, each touching ONE file or
a few closely related symbols. Use only files/symbols that appear in the CODE MAP; never invent names. Subtasks must not add
work the task did not ask for. Reply with ONLY this JSON:
{"subtasks": [{"title": "...", "goal": "...", "files": ["..."], "symbols": ["..."]}]}"""


def propose_messages(goal: str, pack_text: str, allowed: list[str]) -> list[dict]:
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"{pack_text}\n\n# ALLOWED FILES\n{', '.join(sorted(allowed))}\n\n# TASK\n{goal}\n\nReturn the JSON object."}]


def repair_messages(goal: str, pack_text: str, allowed: list[str], feedback: str) -> list[dict]:
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"{pack_text}\n\n# ALLOWED FILES\n{', '.join(sorted(allowed))}\n\n# TASK\n{goal}\n\n"
                                        f"# YOUR PREVIOUS ATTEMPT FAILED VERIFICATION\n{feedback}\n\n"
                                        "Fix the problem. Return the full JSON object again with corrected edits (relative to the ORIGINAL code in CONTEXT)."}]


def localize_messages(goal: str, candidates: str) -> list[dict]:
    return [{"role": "system", "content": LOCALIZE_SYSTEM},
            {"role": "user", "content": f"# TASK\n{goal}\n\n# CANDIDATES (id — signature — doc)\n{candidates}"}]


def decompose_messages(goal: str, code_map: str, candidates: str) -> list[dict]:
    return [{"role": "system", "content": DECOMPOSE_SYSTEM},
            {"role": "user", "content": f"# CODE MAP\n{code_map}\n\n# LIKELY-RELEVANT SYMBOLS\n{candidates}\n\n# TASK\n{goal}"}]
