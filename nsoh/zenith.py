"""ZENITH adapter: expose the harness as the CODEX agent's engine, with the verifier stack as the Action Gate."""
from __future__ import annotations

import os
import tempfile
import time
import uuid

from .config import HarnessConfig
from .index.graph import CodeGraph
from .index.store import Index
from .llm.client import LLM, OllamaLLM
from .memory.constitution import Constitution
from .orchestrator.machine import Orchestrator
from .patching.sandbox import Sandbox
from .textio import write_patch
from .util import run
from .verify.base import Pipeline, VerifyContext
from .verify.checks import default_verifiers
from .input_broker import InputBroker


class CodexEngine:
    def __init__(self, repo, llm: LLM | None = None, **overrides):
        self.cfg = HarnessConfig.load(repo, **overrides)
        self.llm = llm or OllamaLLM(self.cfg.model, self.cfg.ollama_url, self.cfg.num_ctx, self.cfg.embed_model)
        self.con = Constitution.load(self.cfg.repo)

    def submit(self, goal: str, apply: bool = False) -> dict:
        """Executive Core -> CODEX: run a coding goal through the full harness. JSON-serialisable result."""
        rep = Orchestrator(self.cfg, self.llm, self.con, log=lambda *_: None).run(goal, apply=apply)
        return {"ok": rep.ok, "strength": rep.strength, "applied": rep.applied, "patch_path": rep.patch_path,
                "report": rep.to_markdown(), "handoffs": [t.handoff for t in rep.tasks if t.handoff]}

    def gate(self, patch_text: str) -> dict:
        """Action Gate: simulate any proposed patch (from any agent) in a fresh sandbox and verify before approval."""
        name = f"gate-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:8]}"
        sb = Sandbox(self.cfg.repo, self.cfg.state_dir, name, self.con.sensitive_excludes).create()
        idx, pname = None, None
        try:
            idx = Index(sb.path, self.cfg.state_dir / "index.db", self.con.ignore,
                        sensitive_excludes=self.con.sensitive_excludes)
            idx.update()
            g = CodeGraph(idx)
            fd, pname = tempfile.mkstemp(suffix=".patch")
            os.close(fd)
            write_patch(pname, patch_text)
            rc, out = run(["git", "-c", "core.quotepath=false", "apply", pname], sb.path)
            if rc != 0:
                return {"approved": False, "strength": "", "reason": f"patch does not apply: {out[:300]}", "verdicts": []}
            changes = sb.changes()
            if not changes or not sb.diff().strip():
                return {"approved": False, "strength": "", "reason": "patch changes nothing", "verdicts": []}
            verification_code = "\n\n".join(f"# {name}\n{new or ''}" for name, (_old, new) in changes.items())
            broker = InputBroker(llm=self.llm, task="Validate the supplied patch", code=verification_code)
            ctx = VerifyContext(self.cfg, sb, idx, g, self.con, changes, set(), input_broker=broker,
                                allow_test_edits=self.con.allow_test_edits)
            verdicts = Pipeline(default_verifiers()).run(ctx, fail_fast=False)
            bad = [v for v in verdicts if v.failed and v.blocking]
            strength = "strong" if any(v.name in ("tests", "contracts") and v.status == "PASSED" for v in verdicts) else "weak"
            return {"approved": not bad, "strength": strength,
                    "reason": "; ".join(f"{v.name}: {v.summary}" for v in bad) or (
                        "all blocking verifiers passed" + ("" if strength == "strong" else " (weak: no tests or contracts passed)")),
                    "verdicts": [{"name": v.name, "ok": v.ok, "skipped": v.skipped, "status": v.status, "summary": v.summary}
                                 for v in verdicts]}
        finally:
            if pname:
                try:
                    os.unlink(pname)
                except OSError:
                    pass
            if idx is not None:
                idx.close()
            sb.cleanup()
