"""Workspace: one sandboxed, indexed, verifiable view of the repo shared by the agent, REPL, MCP and RPC layers."""
from __future__ import annotations

import os
import tempfile
import uuid
from typing import Any, cast

from ..index.graph import CodeGraph
from ..index.store import Index
from ..memory.constitution import Constitution
from ..patching.edits import EditError, apply_edits, changed_line_count
from ..patching.sandbox import Sandbox, apply_patch_to_repo, sweep_stale_sandboxes
from ..retrieval.hybrid import Searcher
from ..retrieval.structured import StructuredRAG
from ..utilities.config import HarnessConfig
from ..utilities.rejections import RejectionLog, reason_of
from ..utilities.rejections import footer as rejection_footer
from ..utilities.rejections import signature as rejection_signature
from ..utilities.textio import write_patch
from ..verify.base import Pipeline, Verdict, VerifyContext, all_blocking_ok
from ..verify.checks import default_verifiers
from .apcm import EvidenceStore
from .input_broker import InputBroker
from .learn import bootstrap_toolbook
from .symbolbook import SymbolBook
from .toolbook import ToolBook


class Workspace:
    def __init__(self, cfg: HarnessConfig, llm, constitution: Constitution | None = None, telemetry=None):
        self.cfg, self.llm, self.tel = cfg, llm, telemetry
        self.con = constitution or Constitution.load(cfg.repo)
        try:
            sweep_stale_sandboxes(cfg.state_dir)     # sandboxes left behind by processes that no longer exist
        except Exception:
            pass
        self.sb = Sandbox(cfg.repo, cfg.state_dir, f"ws-{uuid.uuid4().hex[:8]}", self.con.sensitive_excludes).create()
        self.index = Index(self.sb.path, cfg.state_dir / "index.db", self.con.ignore, {cfg.state_dirname},
                           self.con.sensitive_excludes)
        self.pipeline = Pipeline(default_verifiers())
        self.evidence = EvidenceStore(cfg.state_dir / "evidence.db")      # immutable record of everything the agent saw
        self.evidence.prune()                                             # retention: very old evidence is dropped
        self.toolbook = ToolBook(cfg.state_dir / "toolbook.json")         # learned per-tool argument knowledge
        bootstrap_toolbook(self.toolbook, cfg.state_dir)                 # learn from sessions that predate v0.4
        self.commits: list[str] = []
        self.rejections = RejectionLog()  # what the model was told about rolled-back edits (repeat detection, vanished files)
        self.repo_dirty = False         # a command changed your real tree behind the sandbox's back
        self.refresh()

    def refresh(self):
        self.index.update()
        self.graph = CodeGraph(self.index)
        if getattr(self, "search", None) is not None:
            self.search.close()
        self.search = Searcher(self.index, self.llm, self.cfg.use_embeddings, self.cfg.state_dir / "emb.db")
        self.srag = StructuredRAG(self.index, self.graph, self.search)
        self.book = SymbolBook(self.index, self.cfg.state_dir / "symbolbook.json")   # persistent valid-symbol memory
        self.book.graph = cast(Any, self.graph)

    def _rejection_guidance(self, files, verdicts) -> str:
        """Tell the model what became of its rolled-back edit, why, and what to do; escalate when it repeats."""
        bad = [v for v in verdicts if v.failed]
        new_files = [f for f in files if not (self.sb.path / f).exists()]
        count = self.rejections.rejected(files, rejection_signature(bad), reason_of(bad), new_files)
        return rejection_footer(files, new_files, bad, count)

    def try_edits(self, edits, commit: bool = True, title: str = "agent edit") -> dict:
        """Apply -> verify in the sandbox. Passing edits are committed (state advances); failures are rolled back."""
        sb = self.sb
        sb.reset()
        notes: list[str] = []          # e.g. a fuzzy (whitespace-tolerant) match, reported back to the caller
        try:
            sb.track(self._existing(apply_edits(sb.path, edits, notes)))
        except EditError as e:
            sb.reset()
            verdicts = [Verdict("apply", False, summary=str(e)[:700])]
            return {"ok": False, "verdicts": verdicts, "diff": "", "lines": 0, "files": [], "guidance": self._rejection_guidance([], verdicts)}
        changes = sb.changes()
        if not changes or not sb.diff().strip():    # a no-op edit must not pass vacuously
            sb.reset()
            verdicts = [Verdict("noop", False, summary="the edit changes nothing (no file differs)")]
            return {"ok": False, "verdicts": verdicts, "diff": "", "lines": 0, "files": [], "guidance": self._rejection_guidance([], verdicts)}
        verification_code = "\n\n".join(f"# {name}\n{new or ''}" for name, (_old, new) in changes.items())
        broker = InputBroker(llm=self.llm, task=title, code=verification_code)
        ctx = VerifyContext(self.cfg, sb, self.index, self.graph, self.con, changes, set(),
                            input_broker=broker, allow_test_edits=True)   # interactive edits: the user directs them
        verdicts = self.pipeline.run(ctx)
        ok = all_blocking_ok(verdicts)
        diff, lines = sb.diff(), sum(changed_line_count(o, n) for o, n in changes.values())
        files = list(changes)
        sb.reset()
        guidance = "" if ok else self._rejection_guidance(files, verdicts)
        if ok and commit:
            sb.track(self._existing(apply_edits(sb.path, edits)))
            sb.commit(f"nsoh: {title}")
            self.commits.append(title)
            self.rejections.accepted(files)
            self.refresh()
        return {"ok": ok, "verdicts": verdicts, "diff": diff, "lines": lines, "files": files, "notes": notes, "guidance": guidance}

    def _existing(self, rels) -> list[str]:
        return [r for r in (rels or []) if (self.sb.path / r).exists()]

    def adopt_changes(self, title: str) -> dict:
        """Changes made to the sandbox by a shell command get the same treatment as an edit: verified, then committed or
        rolled back — so nothing unverified can ride along into /apply."""
        sb = self.sb
        changes = sb.changes()
        if changes and not sb.diff().strip():     # listed as changed but nothing differs: drop it, never verify it
            sb.reset()
            changes = {}
        if not changes:
            return {"ok": True, "noop": True, "verdicts": [], "diff": "", "lines": 0, "files": []}
        verification_code = "\n\n".join(f"# {name}\n{new or ''}" for name, (_old, new) in changes.items())
        broker = InputBroker(llm=self.llm, task=title, code=verification_code)
        ctx = VerifyContext(self.cfg, sb, self.index, self.graph, self.con, changes, set(),
                            input_broker=broker, allow_test_edits=True)   # interactive edits: the user directs them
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

    def carry_over(self, patch: str, titles: list[str]) -> tuple[bool, str]:
        """Re-apply previously verified agent edits on a freshly rebuilt sandbox, through the normal verify-then-commit
        path. -> (ok, reason). On failure the sandbox is left clean."""
        if not patch.strip():
            return True, ""
        fd, name = tempfile.mkstemp(suffix=".patch")
        os.close(fd)
        try:
            write_patch(name, patch)
            try:
                self.sb._git("apply", "--whitespace=nowarn", name)
            except Exception as e:
                self.sb.reset()
                return False, f"the edits no longer apply: {str(e)[:300]}"
        finally:
            try:
                os.unlink(name)
            except OSError:
                pass
        res = self.adopt_changes("carried over: " + "; ".join(titles[-3:]))
        if res.get("noop"):
            return False, "the edits are already present in the destination"
        if not res["ok"]:
            failed = [v.summary for v in res["verdicts"] if not getattr(v, "ok", True)]
            return False, "re-verification failed: " + ("; ".join(failed)[:300] or "unknown")
        self.commits[-1:] = list(titles) or self.commits[-1:]
        return True, ""

    def patch(self) -> str:
        return self.sb.patch_since_base()

    def apply_to_repo(self) -> tuple[bool, str]:
        return apply_patch_to_repo(self.cfg.repo, self.patch())

    def undo_all(self):
        self.sb._git("reset", "-q", "--hard", self.sb.base)
        self.sb._git("clean", "-fdxq")
        self.commits.clear()
        self.refresh()

    def close(self):
        """Always removes the sandbox, even if saving or closing a store fails first. Safe to call twice."""
        if getattr(self, "_closed", False):
            return
        self._closed = True
        try:
            for step in (self.toolbook.save, self.search.close, self.evidence.close, self.index.close):
                try:
                    step()
                except Exception:
                    pass
        finally:
            self.sb.cleanup()
