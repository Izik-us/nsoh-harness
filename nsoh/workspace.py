"""Workspace: one sandboxed, indexed, verifiable view of the repo shared by the agent, REPL, MCP and RPC layers."""
from __future__ import annotations

import uuid

from .config import HarnessConfig
from .index.graph import CodeGraph
from .index.store import Index
from .learn import bootstrap_toolbook
from .memory.constitution import Constitution
from .patching.edits import EditError, apply_edits, changed_line_count
from .patching.sandbox import Sandbox, apply_patch_to_repo
from .retrieval.hybrid import Searcher
from .retrieval.structured import StructuredRAG
from .apcm import EvidenceStore
from .symbolbook import SymbolBook
from .toolbook import ToolBook
from .verify.base import Pipeline, Verdict, VerifyContext, all_blocking_ok
from .verify.checks import default_verifiers
from .input_broker import InputBroker


class Workspace:
    def __init__(self, cfg: HarnessConfig, llm, constitution: Constitution | None = None, telemetry=None):
        self.cfg, self.llm, self.tel = cfg, llm, telemetry
        self.con = constitution or Constitution.load(cfg.repo)
        self.sb = Sandbox(cfg.repo, cfg.state_dir, f"ws-{uuid.uuid4().hex[:8]}", self.con.sensitive_excludes).create()
        self.index = Index(self.sb.path, cfg.state_dir / "index.db", self.con.ignore, {cfg.state_dirname},
                           self.con.sensitive_excludes)
        self.pipeline = Pipeline(default_verifiers())
        self.evidence = EvidenceStore(cfg.state_dir / "evidence.db")      # immutable record of everything the agent saw
        self.toolbook = ToolBook(cfg.state_dir / "toolbook.json")         # learned per-tool argument knowledge
        bootstrap_toolbook(self.toolbook, cfg.state_dir)                 # learn from sessions that predate v0.4
        self.commits: list[str] = []
        self.repo_dirty = False         # a command changed your real tree behind the sandbox's back
        self.refresh()

    def refresh(self):
        self.index.update()
        self.graph = CodeGraph(self.index)
        self.search = Searcher(self.index, self.llm, self.cfg.use_embeddings, self.cfg.state_dir / "emb.db")
        self.srag = StructuredRAG(self.index, self.graph, self.search)
        self.book = SymbolBook(self.index, self.cfg.state_dir / "symbolbook.json")   # persistent valid-symbol memory
        self.book.graph = self.graph

    def try_edits(self, edits, commit: bool = True, title: str = "agent edit") -> dict:
        """Apply -> verify in the sandbox. Passing edits are committed (state advances); failures are rolled back."""
        sb = self.sb
        sb.reset()
        try:
            apply_edits(sb.path, edits)
        except EditError as e:
            sb.reset()
            return {"ok": False, "verdicts": [Verdict("apply", False, summary=str(e)[:700])], "diff": "", "lines": 0, "files": []}
        changes = sb.changes()
        diff = sb.diff()
        if not changes or not diff.strip():
            sb.reset()
            return {"ok": False, "noop": True,
                    "verdicts": [Verdict("apply", False, summary="no-op: edit produced no changed files or diff")],
                    "diff": "", "lines": 0, "files": []}
        verification_code = "\n\n".join(f"# {name}\n{new or ''}" for name, (_old, new) in changes.items())
        broker = InputBroker(llm=self.llm, task=title, code=verification_code)
        ctx = VerifyContext(self.cfg, sb, self.index, self.graph, self.con, changes, set(),
                            input_broker=broker)
        verdicts = self.pipeline.run(ctx)
        ok = all_blocking_ok(verdicts)
        lines = sum(changed_line_count(o, n) for o, n in changes.values())
        files = list(changes)
        sb.reset()
        if ok and commit:
            apply_edits(sb.path, edits)
            sb.commit(f"nsoh: {title}")
            self.commits.append(title)
            self.refresh()
        return {"ok": ok, "verdicts": verdicts, "diff": diff, "lines": lines, "files": files}

    def try_patch(self, patch: str, title: str = "restored verified patch", commit: bool = True) -> dict:
        """Apply a saved unified patch in the sandbox, run the normal verifier pipeline, then commit it.

        This is used when an external run patch is applied to the real repository while
        agent edits are pending. The pending agent patch is rebased onto the refreshed
        repository and must pass verification again before it is kept in the workspace.
        """
        sb = self.sb
        sb.reset()
        ok, message = apply_patch_to_repo(sb.path, patch)
        if not ok:
            sb.reset()
            return {"ok": False, "verdicts": [Verdict("apply", False, summary=message[:700])],
                    "diff": "", "lines": 0, "files": []}
        changes = sb.changes()
        diff = sb.diff()
        if not changes or not diff.strip():
            sb.reset()
            return {"ok": False, "noop": True,
                    "verdicts": [Verdict("apply", False, summary="no-op: patch made no workspace diff")],
                    "diff": "", "lines": 0, "files": []}

        verification_code = "\n\n".join(f"# {name}\n{new or ''}" for name, (_old, new) in changes.items())
        broker = InputBroker(llm=self.llm, task=title, code=verification_code)
        ctx = VerifyContext(self.cfg, sb, self.index, self.graph, self.con, changes, set(),
                            input_broker=broker)
        verdicts = self.pipeline.run(ctx)
        accepted = all_blocking_ok(verdicts)
        diff = sb.diff()
        lines = sum(changed_line_count(old, new) for old, new in changes.values())
        files = list(changes)
        if accepted and commit:
            sb.commit(f"nsoh: {title}")
            self.commits.append(title)
            self.refresh()
        else:
            sb.reset()
        return {"ok": accepted, "verdicts": verdicts, "diff": diff if accepted else "",
                "lines": lines, "files": files}

    def adopt_changes(self, title: str) -> dict:
        """Changes made to the sandbox by a shell command get the same treatment as an edit: verified, then committed or
        rolled back — so nothing unverified can ride along into /apply."""
        sb = self.sb
        changes = sb.changes()
        diff = sb.diff()
        if not changes or not diff.strip():
            sb.reset()
            return {"ok": False, "noop": True,
                    "verdicts": [Verdict("apply", False, summary="no-op: command produced no changed files or diff")],
                    "diff": "", "lines": 0, "files": []}
        verification_code = "\n\n".join(f"# {name}\n{new or ''}" for name, (_old, new) in changes.items())
        broker = InputBroker(llm=self.llm, task=title, code=verification_code)
        ctx = VerifyContext(self.cfg, sb, self.index, self.graph, self.con, changes, set(),
                            input_broker=broker)
        verdicts = self.pipeline.run(ctx)
        ok = all_blocking_ok(verdicts)
        diff, lines, files = sb.diff(), sum(changed_line_count(o, n) for o, n in changes.values()), list(changes)
        if ok:
            sb.commit(f"nsoh: {title}")
            self.commits.append(title)
            self.refresh()
        else:
            sb.reset()
        return {"ok": ok, "noop": False, "verdicts": verdicts, "diff": diff, "lines": lines, "files": files}

    def resync(self) -> int:
        """Rebuild the sandbox from the CURRENT repo (after something changed your real tree). Drops sandbox commits."""
        dropped = len(self.commits)
        self.index.close()
        self.sb.cleanup()
        self.sb = Sandbox(self.cfg.repo, self.cfg.state_dir, f"ws-{uuid.uuid4().hex[:8]}",
                          self.con.sensitive_excludes).create()
        self.index = Index(self.sb.path, self.cfg.state_dir / "index.db", self.con.ignore, {self.cfg.state_dirname},
                           self.con.sensitive_excludes)
        self.commits.clear()
        self.repo_dirty = False
        self.refresh()
        return dropped

    def patch(self) -> str:
        return self.sb.patch_since_base()

    def apply_to_repo(self) -> tuple[bool, str]:
        return apply_patch_to_repo(self.cfg.repo, self.patch())

    def undo_all(self):
        self.sb._git("reset", "-q", "--hard", self.sb.base)
        self.sb._git("clean", "-fdq")
        self.commits.clear()
        self.refresh()

    def close(self):
        self.toolbook.save()
        self.evidence.close()
        self.index.close()
        self.sb.cleanup()
