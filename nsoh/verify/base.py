from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Verdict:
    name: str
    ok: bool
    blocking: bool = True
    skipped: bool = False
    summary: str = ""
    detail: str = ""
    secs: float = 0.0
    raw: str = ""                # the COMPLETE tool output behind `detail` (never compressed; stored as evidence)
    status: str = ""

    def __post_init__(self):
        if not self.status:
            self.status = "SKIPPED" if self.skipped else "PASSED" if self.ok else "FAILED"
        if self.status not in {"PASSED", "FAILED", "SKIPPED", "NOT RUN", "ERROR"}:
            raise ValueError(f"unknown verification status {self.status!r}")
        self.skipped = self.status in {"SKIPPED", "NOT RUN"}
        self.ok = self.status == "PASSED"

    @property
    def failed(self) -> bool:
        return self.status in {"FAILED", "NOT RUN", "ERROR"} or (self.status == "SKIPPED" and self.blocking)


@dataclass
class VerifyContext:
    cfg: Any
    sandbox: Any
    index: Any                       # pre-edit index (sandbox root)
    graph: Any                       # pre-edit graph
    constitution: Any
    changes: dict                    # file -> (old, new)
    allowed_files: set = field(default_factory=set)
    allow_removals: bool = False
    cache: dict = field(default_factory=dict)
    input_broker: Any = None           # shared runtime input resolver; absent in headless contexts
    allow_test_edits: Any = False      # True, or the set of existing test files this change may modify

    @property
    def root(self) -> Path:
        return self.sandbox.path

    @property
    def py_changed(self) -> list[str]:
        return [f for f in self.changes if f.endswith(".py") and self.changes[f][1] is not None]


class Verifier:
    name = "base"
    cost = 0

    def run(self, ctx: VerifyContext) -> Verdict:  # pragma: no cover
        raise NotImplementedError


class Pipeline:
    def __init__(self, verifiers: list[Verifier]):
        self.verifiers = sorted(verifiers, key=lambda v: v.cost)

    def run(self, ctx: VerifyContext, fail_fast: bool = True) -> list[Verdict]:
        out: list[Verdict] = []
        for v in self.verifiers:
            t = time.time()
            try:
                r = v.run(ctx)
            except Exception as e:  # a crashing verifier must not pass a patch
                r = Verdict(v.name, False, summary=f"verifier crashed: {type(e).__name__}: {e}", status="ERROR")
            r.secs = round(time.time() - t, 2)
            out.append(r)
            if fail_fast and r.failed and r.blocking:
                break
        return out


def score(verdicts: list[Verdict], total: int) -> float:
    """Fraction of verifiers explicitly passed; skipped/not-run checks do not count as success."""
    if total <= 0:
        return 0.0
    return sum(1 for v in verdicts if v.status == "PASSED") / total


def verification_confidence(verdicts: list[Verdict], total: int, *, failure_kind: str = "", same_error_twice: bool = False,
                            agreement: float = 1.0, overflow: bool = False) -> float:
    """0..1 confidence in the current fix direction from verification signals (not model self-confidence)."""
    if not verdicts:
        return 0.0
    base = score(verdicts, total)
    # environment failures say nothing about model understanding; keep confidence low but distinct.
    if any(v.status in ("NOT RUN", "ERROR") and v.blocking for v in verdicts) and failure_kind != "coverage":
        return round(min(base, 0.2), 3)
    conf = base
    if failure_kind in ("parse", "noop", "duplicate"):
        conf = min(conf, 0.25)
    elif failure_kind in ("apply", "syntax", "scope"):
        conf = min(conf, 0.35)
    elif failure_kind in ("lint", "graph", "tests", "contracts"):
        conf = min(conf, 0.6)
    if same_error_twice:
        conf -= 0.15
    if agreement < 0.5:
        conf -= (0.5 - agreement) * 0.3
    if overflow:
        conf -= 0.1
    if any(v.name in ("tests", "contracts") and v.status == "PASSED" for v in verdicts):
        conf += 0.15
    return round(max(0.0, min(1.0, conf)), 3)


def all_blocking_ok(verdicts: list[Verdict]) -> bool:
    return bool(verdicts) and all(not v.blocking or v.status == "PASSED" for v in verdicts)
