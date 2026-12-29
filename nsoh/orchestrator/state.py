from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Phase(str, Enum):
    PLAN = "plan"
    LOCALIZE = "localize"
    PACK = "pack"
    PROPOSE = "propose"
    VERIFY = "verify"
    REPAIR = "repair"
    ESCALATE = "escalate"
    DONE = "done"
    FAILED = "failed"


# The only legal transitions. The model never chooses these: code does.
LEGAL = {
    Phase.PLAN: {Phase.LOCALIZE},
    Phase.LOCALIZE: {Phase.PACK, Phase.ESCALATE},
    Phase.PACK: {Phase.PROPOSE, Phase.DONE, Phase.ESCALATE},
    Phase.PROPOSE: {Phase.VERIFY, Phase.PROPOSE, Phase.PACK, Phase.DONE, Phase.ESCALATE},
    Phase.VERIFY: {Phase.DONE, Phase.REPAIR, Phase.PROPOSE, Phase.PACK, Phase.ESCALATE},
    Phase.REPAIR: {Phase.PROPOSE, Phase.ESCALATE},
    Phase.ESCALATE: {Phase.FAILED},
    Phase.DONE: set(),
    Phase.FAILED: set(),
}


@dataclass
class Subtask:
    id: str
    title: str
    goal: str
    files: list = field(default_factory=list)
    symbols: list = field(default_factory=list)


@dataclass
class Proposal:
    edits: list
    confidence: float
    analysis: str
    temperature: float
    ehash: str
    needs: list = field(default_factory=list)


@dataclass
class Attempt:
    n: int
    proposal: Proposal
    verdicts: list
    score: float
    ok: bool
    diff: str
    failure_kind: str = ""
    error_sig: str = ""
    changed_lines: int = 0
    ran: list = field(default_factory=list)
    touched: frozenset = frozenset()
    verify_confidence: float = 0.0


@dataclass
class TaskState:
    subtask: Subtask
    phase: Phase = Phase.PLAN
    targets: list = field(default_factory=list)
    extra_ids: list = field(default_factory=list)
    allowed_files: set = field(default_factory=set)
    widen: int = 0
    repairs: int = 0
    retries: int = 0
    temp_bump: float = 0.0
    decomposed: bool = False
    overflow: bool = False
    pack: Any = None
    pending: list = field(default_factory=list)
    attempts: list = field(default_factory=list)
    feedback: str = ""
    last_failed: Attempt | None = None
    prev_sigs: list = field(default_factory=list)
    needs_log: list = field(default_factory=list)
    history: list = field(default_factory=list)
    result_diff: str = ""
    handoff: str = ""
    children: list = field(default_factory=list)
    strength: str = ""            # strong | weak: whether tests or contracts passed for the accepted attempt
    last_confidence: float = 0.0  # verification confidence (0..1) from the last failed attempt

    def goto(self, phase: Phase, why: str = ""):
        if phase not in LEGAL[self.phase]:
            raise RuntimeError(f"illegal transition {self.phase.value} -> {phase.value}")
        self.history.append(f"{self.phase.value}->{phase.value}" + (f" ({why})" if why else ""))
        self.phase = phase
