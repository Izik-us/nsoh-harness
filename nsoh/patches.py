"""Shared patch layer: ONE place that knows every verified patch NSOH has produced and can apply any of them.

Two producers, two sandboxes, one registry:
  * `agent`  — edits committed in the interactive agent's sandbox (the live session)
  * run ids  — verified patches written by `/run` to .nsoh/runs/<run_id>/patch.diff (+ report.json)
Applying always goes through `git apply --check` first, then marks the patch applied so it is never offered twice."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .patching.sandbox import adapt_patch_line_endings, apply_patch_to_repo
from .textio import read_json, read_patch, write_json, write_patch
from .util import run, sha1


@dataclass
class PatchEntry:
    id: str                 # 'agent' or a run id
    kind: str               # agent | run
    goal: str
    patch: str
    ts: float
    applied: bool = False

    @property
    def files(self) -> list[str]:
        return re.findall(r"^diff --git a/(\S+) b/", self.patch, re.M)

    @property
    def counts(self) -> tuple[int, int]:
        add = sum(1 for l in self.patch.split("\n") if l.startswith("+") and not l.startswith("+++"))
        rem = sum(1 for l in self.patch.split("\n") if l.startswith("-") and not l.startswith("---"))
        return add, rem

    def line(self) -> str:
        a, r = self.counts
        state = "applied" if self.applied else "pending"
        f = self.files
        return f"{self.id:<17} {state:<8} +{a}/-{r}  {len(f)} file(s)  {self.goal[:60]}"


def resolve_run_reference(runs: list[PatchEntry], ref: str | None) -> tuple[PatchEntry | None, str]:
    """Resolve run references: exact id, list number, then a unique prefix."""
    if not runs:
        return None, "no verified runs are available; /run-history lists them"
    if not ref or ref == "last":
        return runs[0], ""
    exact = [entry for entry in runs if entry.id == ref]
    if exact:
        return exact[0], ""
    if ref.isdigit():
        index = int(ref)
        if 1 <= index <= len(runs):
            return runs[index - 1], ""
    matches = [entry for entry in runs if entry.id.startswith(ref)]
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        candidates = ", ".join(entry.id for entry in matches)
        return None, f"ambiguous run prefix {ref!r}; choose one of: {candidates}"
    return None, f"no such run {ref!r}; /run-history lists them"


class PatchStore:
    def __init__(self, cfg, ws=None):
        self.cfg, self.ws = cfg, ws
        self.runs_dir = Path(cfg.state_dir) / "runs"

    # ------------------------------------------------------------ discovery
    def runs(self) -> list[PatchEntry]:
        out = []
        for d in sorted(self.runs_dir.glob("*/"), reverse=True) if self.runs_dir.exists() else []:
            pj, pd = d / "report.json", d / "patch.diff"
            if not pj.exists() or not pd.exists():
                continue
            meta = read_json(pj)
            if not isinstance(meta, dict):
                continue
            if not meta.get("ok"):
                continue
            out.append(PatchEntry(meta.get("run_id", d.name), "run", meta.get("goal", ""), read_patch(pd), pd.stat().st_mtime,
                                  bool(meta.get("applied"))))
        return out

    def agent(self) -> PatchEntry | None:
        ws = self.ws
        if ws is None or not ws.commits:
            return None
        patch = ws.patch()
        if not patch.strip():
            return None
        return PatchEntry("agent", "agent", f"{len(ws.commits)} verified edit(s) in this session: " + "; ".join(ws.commits[-3:]),
                          patch, 0.0, sha1(patch) == getattr(ws, "applied_hash", None))

    def entries(self) -> list[PatchEntry]:
        a = self.agent()
        return ([a] if a else []) + self.runs()

    def pending(self) -> list[PatchEntry]:
        return [e for e in self.entries() if not e.applied]

    def get(self, ref: str | None) -> PatchEntry | None:
        es = self.entries()
        if not es:
            return None
        if not ref or ref == "last":
            runs = [e for e in es if e.kind == "run"]
            return runs[0] if runs else es[0]
        if ref.isdigit() and 1 <= int(ref) <= len(es):
            return es[int(ref) - 1]
        return next((e for e in es if e.id == ref or e.id.startswith(ref)), None)

    def save_recovery(self, patch: str, goal: str) -> Path:
        """Persist a patch that could not be restored, making it visible in run history."""
        import time
        import uuid

        run_id = f"recovery-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        directory = self.runs_dir / run_id
        directory.mkdir(parents=True, exist_ok=False)
        patch_path = directory / "patch.diff"
        write_patch(patch_path, patch)
        write_json(directory / "report.json", {
            "run_id": run_id,
            "goal": goal,
            "ok": True,
            "applied": False,
            "patch": str(patch_path),
            "recovery": True,
        }, indent=2)
        return patch_path

    # ------------------------------------------------------------ apply
    def check(self, e: PatchEntry) -> tuple[bool, str]:
        import os
        import tempfile
        fd, name = tempfile.mkstemp(suffix=".patch")
        os.close(fd)
        try:
            root = Path(self.cfg.repo).expanduser().resolve()
            write_patch(name, adapt_patch_line_endings(root, e.patch))
            env = {"GIT_CEILING_DIRECTORIES": str(root.parent.resolve())}
            rc, out = run(["git", "-c", "core.quotepath=false", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "apply", "--check", name], root, env=env, exact=True)
            return rc == 0, out.strip()
        finally:
            try:
                os.unlink(name)
            except OSError:
                pass

    def apply(self, e: PatchEntry) -> tuple[bool, str]:
        if e.applied:
            return False, f"{e.id} was already applied"
        ok, msg = apply_patch_to_repo(self.cfg.repo, e.patch)
        if not ok:
            return False, msg.strip() or "git apply refused the patch (your repo changed since it was made?)"
        if e.kind == "agent" and self.ws is not None:
            self.ws.applied_hash = sha1(e.patch)
        elif e.kind == "run":
            pj = self.runs_dir / e.id / "report.json"
            meta = read_json(pj)
            if isinstance(meta, dict):
                meta["applied"] = True
                write_json(pj, meta, indent=2)
        return True, f"applied {e.id}: +{e.counts[0]}/-{e.counts[1]} in {', '.join(e.files)}"
