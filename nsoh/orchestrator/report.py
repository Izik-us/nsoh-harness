from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..textio import write_json, write_patch, write_text
from .state import TaskState


@dataclass
class RunReport:
    run_id: str
    goal: str
    ok: bool = False
    tasks: list = field(default_factory=list)
    patch: str = ""
    patch_path: str = ""
    applied: bool = False
    notes: list = field(default_factory=list)
    changed_tests: list[str] = field(default_factory=list)

    def _task_md(self, t: TaskState, depth: int = 0) -> list[str]:
        pad = "  " * depth
        out = [f"{pad}- **{t.subtask.id} {t.subtask.title}** → `{t.phase.value}`  (repairs={t.repairs}, widen={t.widen}, retries={t.retries})"]
        out.append(f"{pad}  - transitions: {' '.join(t.history)}")
        for a in t.attempts:
            vs = ", ".join(f"{v.name}{'✓' if not v.failed else '✗'}{'(skip)' if v.skipped else ''}" for v in a.verdicts)
            out.append(f"{pad}  - attempt {a.n} (T={a.proposal.temperature:.2f}, conf={a.proposal.confidence:.2f}, {a.changed_lines} lines): {vs}"
                       + (f" — {a.error_sig}" if a.error_sig else ""))
        if t.handoff:
            out.append(f"{pad}  - handoff dossier: `{t.handoff}`")
        for c in t.children:
            out += self._task_md(c, depth + 1)
        return out

    def to_markdown(self) -> str:
        lines = [f"# NSOH run {self.run_id}", f"**Goal:** {self.goal}", f"**Result:** {'VERIFIED PATCH' if self.ok else 'NOT COMPLETED'}"
                 + (" (applied to repo)" if self.applied else ""), ""]
        if self.changed_tests:
            lines += ["", "**Changed test/configuration files:**"]
            lines += [f"- `{path}`" for path in self.changed_tests]
        for t in self.tasks:
            lines += self._task_md(t)
        lines += [""] + [f"- note: {n}" for n in self.notes]
        if self.patch_path:
            lines.append(f"\nPatch: `{self.patch_path}`")
        return "\n".join(lines)

    def save(self, state_dir: Path):
        d = Path(state_dir) / "runs" / self.run_id
        d.mkdir(parents=True, exist_ok=True)
        write_text(d / "report.md", self.to_markdown())
        if self.patch:
            write_patch(d / "patch.diff", self.patch)
            self.patch_path = str(d / "patch.diff")
        write_json(d / "report.json", {"run_id": self.run_id, "goal": self.goal, "ok": self.ok,
                                       "applied": self.applied, "patch": self.patch_path,
                                       "changed_tests": self.changed_tests}, indent=2)
