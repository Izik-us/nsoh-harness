"""Shared patch layer: ONE place that knows every verified patch NSOH has produced and can apply any of them.

Two producers, two sandboxes, one registry:
  * `agent`  — edits committed in the interactive agent's sandbox (the live session)
  * run ids  — verified patches written by `/run` to .nsoh/runs/<run_id>/patch.diff (+ report.json)
Applying always goes through `git apply --check` first, then marks the patch applied so it is never offered twice."""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .patching.sandbox import (
    adapt_patch_line_endings,
    apply_patch_to_repo,
    git_apply_env,
)
from .utilities.textio import read_json, read_patch, write_json, write_patch, write_text
from .utilities.util import run_split, sha1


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


def resolve_ref(entries: list, ref: str) -> tuple["PatchEntry | None", str]:
    """Which entry a user reference means: exact id, then list number (1-based), then a UNIQUE id prefix.
    -> (entry, "") or (None, reason). Shared by the REPL and the CLI so both resolve the same way."""
    ref = str(ref or "").strip()
    if not ref:
        return None, "no patch reference given"
    exact = [e for e in entries if e.id == ref]
    if exact:
        return exact[0], ""
    if ref.isdigit() and 1 <= int(ref) <= len(entries):
        return entries[int(ref) - 1], ""
    pre = [e for e in entries if e.id.startswith(ref)]
    if len(pre) == 1:
        return pre[0], ""
    if pre:
        return None, f"'{ref}' matches {len(pre)} patches: " + ", ".join(e.id for e in pre[:10]) + " (give more of the id)"
    return None, f"no patch '{ref}'"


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
        return resolve_ref(es, ref)[0]

    def find(self, ref: str | None) -> tuple[PatchEntry | None, str]:
        """Like get, but says why nothing was found (unknown or ambiguous reference)."""
        if not ref or ref == "last":
            e = self.get(ref)
            return e, "" if e else "no verified patches yet"
        return resolve_ref(self.entries(), ref)

    # ------------------------------------------------------------ apply
    def check(self, e: PatchEntry) -> tuple[bool, str]:
        import os
        import tempfile
        fd, name = tempfile.mkstemp(suffix=".patch")
        os.close(fd)
        try:
            root = Path(self.cfg.repo).expanduser().resolve()
            write_patch(name, adapt_patch_line_endings(root, e.patch))
            rc, out, err = run_split(["git", "-c", "core.quotepath=false", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "apply", "--check", name], root,
                                     env=git_apply_env(root))
            return rc == 0, (out + err).strip()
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

    # ------------------------------------------------------------ keeping agent edits safe
    def save_agent_patch(self, patch: str, goal: str, note: str = "") -> str:
        """Write the agent's sandbox patch as a pending entry under runs/ so it survives the sandbox. -> run id."""
        run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        d = self.runs_dir / run_id
        d.mkdir(parents=True, exist_ok=True)
        write_patch(d / "patch.diff", patch)
        write_text(d / "report.md", f"# NSOH saved agent edits {run_id}\n\n**Goal:** {goal}\n\n{note}\n\nPatch: `{d / 'patch.diff'}`\n")
        write_json(d / "report.json", {"run_id": run_id, "goal": goal, "ok": True, "applied": False,
                                       "patch": str(d / "patch.diff"), "source": "agent", "note": note}, indent=2)
        return run_id

    def save_pending_agent(self, note: str) -> str | None:
        """If the sandbox holds verified, unapplied agent edits, save them under runs/. -> run id or None."""
        e = self.agent()
        if e is None or e.applied:
            return None
        return self.save_agent_patch(e.patch, e.goal, note)

    def after_apply(self, e: PatchEntry) -> dict:
        """Call after `apply(e)` succeeded: rebuild the sandbox from the changed destination.
        If e was a run patch, the agent's own pending edits are carried over through the verified path; if that
        fails they are saved under runs/ instead. -> {dropped, carried, saved, error}"""
        ws = self.ws
        info = {"dropped": 0, "carried": 0, "saved": None, "error": ""}
        if ws is None:
            return info
        pending = self.agent() if e.kind != "agent" else None
        if pending is not None and pending.applied:
            pending = None
        titles = list(ws.commits)
        dropped = ws.resync()
        if e.kind == "agent":
            info["dropped"] = dropped
            return info
        if pending is None:
            return info
        ok, err = ws.carry_over(pending.patch, titles)
        if ok:
            info["carried"] = len(titles)
        else:
            info["error"] = err
            info["saved"] = self.save_agent_patch(
                pending.patch, pending.goal, f"saved because it could not be re-applied after {e.id} was applied: {err}")
        return info
