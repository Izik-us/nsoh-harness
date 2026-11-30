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

    @property
    def failed(self) -> bool:
        return (not self.ok) and not self.skipped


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
                r = Verdict(v.name, False, summary=f"verifier crashed: {type(e).__name__}: {e}")
            r.secs = round(time.time() - t, 2)
            out.append(r)
            if fail_fast and r.failed and r.blocking:
                break
        return out


def score(verdicts: list[Verdict], total: int) -> float:
    """Fraction of verifiers passed (skips count as passed); used to rank failed attempts."""
    if total <= 0:
        return 0.0
    return sum(1 for v in verdicts if not v.failed) / total


def all_blocking_ok(verdicts: list[Verdict]) -> bool:
    return bool(verdicts) and not any(v.failed and v.blocking for v in verdicts)
