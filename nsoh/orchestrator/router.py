"""Dynamic routing: a pure function from observable signals to the next action. Trivially testable."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Action(str, Enum):
    REPAIR = "repair"          # feed compressed failure back to the model
    RETRY = "retry"            # re-sample with higher temperature / fresh seeds
    WIDEN = "widen"            # give the model more verified context
    DECOMPOSE = "decompose"    # split into smaller subtasks
    ESCALATE = "escalate"      # hand off to a human / larger model with a full dossier


@dataclass
class Signals:
    failure_kind: str          # parse | noop | duplicate | apply | syntax | scope | lint | graph | tests | contracts
    repairs: int = 0
    retries: int = 0
    widen: int = 0
    max_repairs: int = 3
    agreement: float = 1.0     # structural agreement across samples (0..1)
    same_error_twice: bool = False
    overflow: bool = False     # target code did not fit the context budget
    decomposed: bool = False
    needs_resolved: bool = False   # model asked for symbols the harness could resolve
    status: str = ""           # status of the failing verdict: FAILED | NOT RUN | ERROR | SKIPPED
    confidence: float = 1.0    # verification confidence (0..1), computed at verify stage


def decide(s: Signals) -> Action:
    if s.status in ("NOT RUN", "ERROR") and s.failure_kind != "coverage":
        return Action.ESCALATE    # the environment failed (missing tool, timeout, skipped mandatory check), not the patch
    if s.overflow and not s.decomposed:
        return Action.DECOMPOSE
    k = s.failure_kind
    if k in ("parse", "noop", "duplicate"):
        if s.needs_resolved and s.widen < 2:
            return Action.WIDEN
        if s.retries < 3:
            return Action.RETRY
        if s.confidence < 0.35 and not s.decomposed:
            return Action.DECOMPOSE
        return Action.WIDEN if s.widen < 2 else Action.ESCALATE
    if s.repairs >= s.max_repairs:
        return Action.DECOMPOSE if not s.decomposed else Action.ESCALATE
    if k in ("apply", "syntax", "scope", "lint"):
        if s.confidence < 0.25 and s.repairs >= 2 and s.widen < 2:
            return Action.WIDEN
        if s.confidence < 0.2 and s.repairs >= 2 and not s.decomposed:
            return Action.DECOMPOSE
        return Action.REPAIR
    if k in ("graph", "tests", "contracts"):
        if s.repairs >= 1 and s.widen < 2 and (s.same_error_twice or s.agreement < 0.5 or s.confidence < 0.35):
            return Action.WIDEN   # repeated identical failure / low confidence => the model is missing context, not effort
        if s.confidence < 0.2 and not s.decomposed and s.repairs >= 2:
            return Action.DECOMPOSE
        if s.confidence < 0.15 and s.decomposed:
            return Action.ESCALATE
        return Action.REPAIR
    if s.confidence < 0.2 and not s.decomposed:
        return Action.DECOMPOSE
    return Action.REPAIR
