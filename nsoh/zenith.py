"""ZENITH adapter: expose the harness as the CODEX agent's engine, with the verifier stack as the Action Gate."""
from __future__ import annotations

import os
import tempfile
import time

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
        self.llm = llm or OllamaLLM(self.cfg.model, self.cfg.ollama_url, self.cfg.num_ctx, self.cfg.embed_model, repo=self.cfg.repo)
        self.con = Constitution.load(self.cfg.repo)

    def submit(self, goal: str, apply: bool = False) -> dict:
        """Executive Core -> CODEX: run a coding goal through the full harness. JSON-serialisable result."""
        rep = Orchestrator(self.cfg, self.llm, self.con, log=lambda *_: None).run(goal, apply=apply)
        return {"ok": rep.ok, "applied": rep.applied, "patch_path": rep.patch_path, "report": rep.to_markdown(),
                "handoffs": [t.handoff for t in rep.tasks if t.handoff]}

    def gate(self, patch_text: str) -> dict:
        """Action Gate: simulate any proposed patch (from any agent) in a fresh sandbox and verify before approval."""
        name = f"gate-{time.strftime('%H%M%S')}"
        sb = Sandbox(self.cfg.repo, self.cfg.state_dir, name, self.con.sensitive_excludes).create()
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
                return {"approved": False, "reason": f"patch does not apply: {out[:300]}", "verdicts": []}
            changes = sb.changes()
            verification_code = "\n\n".join(f"# {name}\n{new or ''}" for name, (_old, new) in changes.items())
            broker = InputBroker(llm=self.llm, task="Validate the supplied patch", code=verification_code)
            ctx = VerifyContext(self.cfg, sb, idx, g, self.con, changes, set(), input_broker=broker)
            verdicts = Pipeline(default_verifiers()).run(ctx, fail_fast=False)
            bad = [v for v in verdicts if v.failed and v.blocking]
            return {"approved": not bad, "reason": "; ".join(f"{v.name}: {v.summary}" for v in bad) or "all blocking verifiers passed",
                    "verdicts": [{"name": v.name, "ok": v.ok, "skipped": v.skipped, "summary": v.summary} for v in verdicts]}
        finally:
            sb.cleanup()
