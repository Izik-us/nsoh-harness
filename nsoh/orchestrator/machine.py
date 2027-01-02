"""The orchestrator: an explicit state machine. Code owns control flow; the model fills typed slots.

PLAN -> LOCALIZE -> PACK -> PROPOSE(best-of-N) -> VERIFY -> {DONE | REPAIR | RETRY | WIDEN | DECOMPOSE | ESCALATE}
"""
from __future__ import annotations

import re
import time
import uuid
from collections import Counter
from itertools import combinations

from ..core.apcm import EvidenceStore, fit_feedback
from ..core.input_broker import InputBroker
from ..core.schemas import EDIT_SCHEMA, localize_schema
from ..index.graph import CodeGraph
from ..index.store import Index, index_counts
from ..index.summaries import Summarizer
from ..index.symbols import is_test_file
from ..llm.client import LLM
from ..memory.constitution import Constitution
from ..memory.episodic import Episodic, edit_hash, error_sig
from ..patching.edits import (
    EditError,
    apply_edits,
    changed_line_count,
    diff_symbols,
    parse_edits,
)
from ..patching.sandbox import Sandbox, apply_patch_to_repo
from ..retrieval.hybrid import Searcher
from ..retrieval.packer import Packer
from ..utilities.config import HarnessConfig, reply_limit
from ..utilities.textio import write_text
from ..utilities.util import clip, sha1
from ..verify.base import Pipeline, Verdict, VerifyContext, all_blocking_ok, score, verification_confidence
from ..verify.checks import default_verifiers
from .decompose import Decomposer
from .prompts import localize_messages, propose_messages, repair_messages
from .report import RunReport
from .router import Action, Signals, decide
from .state import Attempt, Phase, Proposal, Subtask, TaskState

_REMOVAL_RE = re.compile(r"\b(remov(e|es|ed|ing|al)|delet(e|es|ed|ing|ion))\b", re.I)
ENVIRONMENT_STATUSES = ("NOT RUN", "ERROR")


def _strength(verdicts) -> str:
    """strong only when a tests or contracts verdict actually PASSED; skipped / not-run checks are weak."""
    return "strong" if any(v.name in ("tests", "contracts") and v.status == "PASSED" for v in verdicts) else "weak"


def _task_strength(t) -> str:
    if t.children:
        return "strong" if all(_task_strength(c) == "strong" for c in t.children) else "weak"
    return t.strength or "weak"


class Orchestrator:
    def __init__(self, cfg: HarnessConfig, llm: LLM, constitution: Constitution | None = None,
                 log=print, verifiers=None):
        self.cfg, self.llm, self.log = cfg, llm, log
        self.con = constitution or Constitution.load(cfg.repo)
        self.episodes = Episodic(cfg.state_dir / "episodes.db")
        self.evidence = EvidenceStore(cfg.state_dir / "evidence.db")      # full verifier output / feedback is kept here, always
        self.pipeline = Pipeline(verifiers or default_verifiers())
        self.run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        self.sb: Sandbox | None = None

    # ------------------------------------------------------------------ setup
    def _reindex(self):
        self.index.update()
        self.graph = CodeGraph(self.index)
        if getattr(self, "search", None) is not None:
            self.search.close()
        self.search = Searcher(self.index, self.llm, self.cfg.use_embeddings, self.cfg.state_dir / "emb.db")
        summ = Summarizer(self.index, self.llm, self.cfg.state_dir / "summaries.db")
        try:
            self.summaries = summ.cached()
        finally:
            summ.close()
        self.packer = Packer(self.graph, self.cfg, self.con, self.summaries)
        self.decomposer = Decomposer(self.cfg, self.llm, self.graph, self.search)

    def _go(self, state: TaskState, phase: Phase, why: str = ""):
        self.log(f"  [{state.subtask.id}] {state.phase.value} -> {phase.value}" + (f"  ({why})" if why else ""))
        state.goto(phase, why)

    # ------------------------------------------------------------------ public
    def run(self, goal: str, apply: bool = False, subtasks: list[Subtask] | None = None) -> RunReport:
        report = RunReport(self.run_id, goal)
        self.sb = Sandbox(self.cfg.repo, self.cfg.state_dir, self.run_id, self.con.sensitive_excludes)
        created = False
        try:
            self.sb.create()
            created = True
            if self.sb.skipped_big:
                report.notes.append(f"{len(self.sb.skipped_big)} large file(s) not copied into sandbox (tests needing them may skip/fail)")
            if self.sb.skipped_symlinks:
                report.notes.append(f"{len(self.sb.skipped_symlinks)} symlink(s) not copied into sandbox")
            if self.sb.skipped_sensitive:
                report.notes.append(f"{len(self.sb.skipped_sensitive)} sensitive path(s) excluded from the sandbox")
            self.index = Index(self.sb.path, self.cfg.state_dir / "index.db", self.con.ignore, {self.cfg.state_dirname},
                               self.con.sensitive_excludes)
            self._reindex()
            files, symbols = index_counts(self.index.stats)
            self.log(f"indexed {files} files / {symbols} symbols")
            subs = subtasks or self.decomposer.plan(goal)
            self.log(f"plan: {len(subs)} subtask(s): " + "; ".join(s.title for s in subs))
            report.ok = True
            for st in subs:
                state = self._execute(st, 0)
                report.tasks.append(state)
                if state.phase != Phase.DONE:
                    report.ok = False
                    break   # later subtasks may depend on this one
            report.patch = self.sb.patch_since_base() if report.ok else ""
            if report.ok and not report.patch.strip():
                report.ok = False
                report.notes.append("no change: the accepted edits leave the code as it was (empty patch)")
            if report.ok:
                report.strength = "strong" if all(_task_strength(t) == "strong" for t in report.tasks) else "weak"
                paths = re.findall(r"^(?:\+\+\+ b|--- a)/(.+)$", report.patch, re.M)
                report.tests_changed = sorted({p for p in paths if is_test_file(p)})
                if report.tests_changed:
                    report.notes.append(f"patch changes test file(s): {', '.join(report.tests_changed)}")
            if report.ok and apply:
                ok, msg = apply_patch_to_repo(self.cfg.repo, report.patch)
                report.applied = ok
                report.notes.append("patch applied to repo" if ok else f"patch did not apply cleanly: {msg[:200]}")
            report.save(self.cfg.state_dir)
            return report
        finally:
            if hasattr(self, "index"):
                self.index.close()
            if created:
                self.sb.cleanup()
            self.evidence.close()
            self.episodes.close()
            if getattr(self, "search", None) is not None:
                self.search.close()

    # ------------------------------------------------------------------ FSM
    def _execute(self, st: Subtask, depth: int) -> TaskState:
        state = TaskState(st)
        self._go(state, Phase.LOCALIZE)
        handlers = {Phase.LOCALIZE: self._localize, Phase.PACK: self._pack, Phase.PROPOSE: self._propose,
                    Phase.VERIFY: self._verify, Phase.REPAIR: self._repair, Phase.ESCALATE: self._escalate}
        steps = 0
        while state.phase not in (Phase.DONE, Phase.FAILED):
            steps += 1
            if steps > self.cfg.max_steps and state.phase != Phase.ESCALATE:
                state.phase = Phase.VERIFY if state.phase == Phase.VERIFY else state.phase
                self._go(state, Phase.ESCALATE, "step budget exhausted")
                continue
            handlers[state.phase](state, depth)
        return state

    def _localize(self, state: TaskState, depth: int):
        st, idx = state.subtask, self.index
        grounded = [h[0].id for n in st.symbols if (h := idx.find(n))]
        if not grounded and st.files:
            grounded = [i for i, _ in self.search.query(st.goal, 12) if idx.symbols[i].file in st.files][:2]
        if grounded:
            targets = grounded[:4]
        else:
            cands = [i for i, _ in self.search.query(f"{st.title} {st.goal}", 12)]
            if not cands:
                return self._go(state, Phase.ESCALATE, "no candidates found")
            cand_txt = "\n".join(f"{i} — {idx.symbols[i].signature[:110]} — {idx.symbols[i].doc[:60]}" for i in cands)
            res = self.llm.chat(localize_messages(st.goal, cand_txt), schema=localize_schema(cands), temperature=0.1,
                                max_tokens=reply_limit(self.cfg))
            targets = [t for t in (res.data or {}).get("targets", []) if t in cands] if res.ok else []
            targets = targets or cands[:2]
        state.targets = list(dict.fromkeys(targets))
        state.allowed_files = {idx.symbols[t].file for t in state.targets} | {f for f in st.files if f in idx.files}
        self._go(state, Phase.PACK, f"targets={[idx.symbols[t].qualname for t in state.targets]}")

    def _pack(self, state: TaskState, depth: int):
        lessons = self.episodes.lessons(state.targets)
        pack = self.packer.build(state.subtask.goal, state.targets, state.widen, state.extra_ids, lessons)
        state.pack, state.overflow = pack, pack.overflow
        self.log(f"    pack {pack.tokens} tok {pack.sections}" + (f" WARN {pack.warnings}" if pack.warnings else ""))
        if pack.overflow and not state.decomposed:
            return self._decompose(state, depth)
        self._go(state, Phase.PROPOSE)

    def _resolve_needs(self, state: TaskState) -> bool:
        added = False
        for name in state.needs_log:
            for h in self.index.find(name)[:1]:
                if h.id not in state.targets and h.id not in state.extra_ids:
                    state.extra_ids.append(h.id)
                    added = True
            if name in self.index.files:     # context only: a requested file never becomes editable
                mid = f"{name}::<module>"
                if mid in self.index.symbols and mid not in state.extra_ids:
                    state.extra_ids.append(mid)
                    added = True
        state.needs_log = []
        return added

    def _propose(self, state: TaskState, depth: int):
        assert self.sb is not None
        st, cfg = state.subtask, self.cfg
        allowed = sorted(state.allowed_files | (state.pack.files if state.widen else set()))
        msgs = (repair_messages(st.goal, state.pack.text, allowed, state.feedback) if state.feedback
                else propose_messages(st.goal, state.pack.text, allowed))
        n = max(2, cfg.n_samples - 1) if state.feedback else cfg.n_samples
        pending, kinds = [], Counter()
        for i in range(n):
            temp = min(1.0, cfg.temps[(state.retries + i) % len(cfg.temps)] + state.temp_bump)
            seed = int(sha1(f"{self.run_id}:{st.id}:{state.retries}:{state.repairs}:{state.widen}:{i}")[:8], 16)
            res = self.llm.chat(msgs, schema=EDIT_SCHEMA, temperature=temp, seed=seed, max_tokens=reply_limit(cfg))
            if not res.ok:
                kinds["parse"] += 1
                if getattr(res, "kind", "") == "truncated":
                    self.log(f"    proposal {i + 1} truncated at the reply limit ({reply_limit(cfg)} tokens)")
                continue
            try:
                edits = parse_edits(res.data)
            except Exception:
                kinds["parse"] += 1
                continue
            if not edits:
                kinds["noop"] += 1
                state.needs_log += [str(x) for x in res.data.get("needs", [])]
                continue
            h = edit_hash(edits, self.sb.path)      # keyed on the edit AND the content it applies to
            if h in {p.ehash for p in pending} or self.episodes.seen_failed(h, st.goal):
                kinds["duplicate"] += 1
                continue
            pending.append(Proposal(edits, float(res.data.get("confidence", 0.5) or 0.5), str(res.data.get("analysis", "")), temp, h,
                                    [str(x) for x in res.data.get("needs", [])]))
        self.log(f"    proposals: {len(pending)} usable, rejected {dict(kinds)}")
        if pending:
            state.pending = pending
            return self._go(state, Phase.VERIFY)
        kind = kinds.most_common(1)[0][0] if kinds else "parse"
        self._route(state, kind, needs_resolved=self._resolve_needs(state))

    def _evaluate(self, state: TaskState, prop: Proposal, n: int) -> Attempt:
        sb = self.sb
        assert sb is not None
        sb.reset()
        changes: dict = {}
        try:
            apply_edits(sb.path, prop.edits)
        except EditError as e:
            verdicts, diff = [Verdict("apply", False, summary=str(e)[:700])], ""
        else:
            changes = sb.changes()
            diff = sb.diff() or "" if changes else ""
            if not changes or not diff.strip():     # a no-op must never pass vacuously (nothing to verify)
                verdicts, changes = [Verdict("noop", False, summary="the edit changes nothing (no file differs)")], {}
            else:
                allowed = set(state.allowed_files) | (state.pack.files if state.widen else set())
                verification_code = "\n\n".join(f"# {name}\n{new or ''}" for name, (_old, new) in changes.items())
                broker = InputBroker(llm=self.llm, task=state.subtask.goal, code=verification_code)
                ctx = VerifyContext(self.cfg, sb, self.index, self.graph, self.con, changes, allowed,
                                    allow_removals=bool(_REMOVAL_RE.search(state.subtask.goal)),
                                    allow_test_edits=self.con.allow_test_edits or {f for f in state.subtask.files if is_test_file(f)},
                                    input_broker=broker)
                verdicts = self.pipeline.run(ctx)
        touched = frozenset(f"{f}::{q}" for f, (o, nw) in changes.items() if f.endswith(".py")
                            for q in (lambda d: d["modified"] + d["added"] + d["removed"])(diff_symbols(f, o, nw)))
        lines = sum(changed_line_count(o, nw) for o, nw in changes.values())
        sb.reset()
        assert verdicts is not None
        failing = next((v for v in verdicts if v.failed and v.blocking), None)
        ok = all_blocking_ok(verdicts) and bool(prop.edits) and bool(changes)
        total = len(self.pipeline.verifiers) + (1 if verdicts and verdicts[0].name in ("apply", "noop") else 0)
        sc = score(verdicts, total)
        kind = failing.name if failing else ""
        conf = verification_confidence(verdicts, total, failure_kind=kind, overflow=state.overflow)
        a = Attempt(n, prop, verdicts, sc, ok, diff, kind, error_sig(failing.summary) if failing else "", lines,
                    [v.name for v in verdicts if not v.skipped], touched, conf)
        if ok or (failing and failing.status not in ENVIRONMENT_STATUSES):
            # an environment problem (missing tool, timeout, skipped mandatory check) says nothing about the patch:
            # never remember it as a dead end
            self.episodes.record(state.subtask.goal, state.targets, prop.ehash, a.failure_kind or "pass", a.error_sig, ok,
                                 prop.analysis or f"edit {', '.join(sorted({e.file for e in prop.edits}))}")
        failure_summary = failing.summary if failing else "no failure"
        self.log(f"    attempt {n}: " + ("PASS" if ok else f"FAIL[{a.failure_kind}] {clip(failure_summary, 110)}")
                 + f"  conf={a.verify_confidence:.2f} (ran: {','.join(a.ran)})")
        return a

    def _verify(self, state: TaskState, depth: int):
        attempts = [self._evaluate(state, p, len(state.attempts) + k + 1) for k, p in enumerate(state.pending)]
        state.attempts += attempts
        state.pending = []
        passing = [a for a in attempts if a.ok]
        if passing:   # best-of-N with the verifier as reward: strongest verification, then smallest diff, then confidence
            return self._accept(state, min(passing, key=lambda a: (_strength(a.verdicts) != "strong", a.changed_lines,
                                                                   -a.proposal.confidence)))
        best = max(attempts, key=lambda a: (a.score, -a.changed_lines))
        state.last_failed = best
        pairs = list(combinations(attempts, 2))
        agree = (sum(len(a.touched & b.touched) / max(1, len(a.touched | b.touched)) for a, b in pairs) / len(pairs)) if pairs else 1.0
        twice = best.error_sig in state.prev_sigs
        state.prev_sigs.append(best.error_sig)
        failing = next((v for v in best.verdicts if v.failed and v.blocking), None)
        total = len(self.pipeline.verifiers) + (1 if best.verdicts and best.verdicts[0].name in ("apply", "noop") else 0)
        state.last_confidence = verification_confidence(best.verdicts, total, failure_kind=best.failure_kind,
                                                        same_error_twice=twice, agreement=agree, overflow=state.overflow)
        best.verify_confidence = state.last_confidence
        self._route(state, best.failure_kind, agreement=agree, same_error_twice=twice,
                    status=failing.status if failing else "", confidence=state.last_confidence)

    def _accept(self, state: TaskState, a: Attempt):
        assert self.sb is not None
        self.sb.reset()
        apply_edits(self.sb.path, a.proposal.edits)
        self.sb.commit(f"nsoh: {state.subtask.title}")
        state.result_diff = a.diff
        state.strength = _strength(a.verdicts)
        self._reindex()
        self._go(state, Phase.DONE, "verified" + (" (WEAK: no tests/contracts passed)" if state.strength == "weak" else ""))

    def _route(self, state: TaskState, kind: str, agreement: float = 1.0, same_error_twice: bool = False,
               needs_resolved: bool = False, status: str = "", confidence: float = 1.0):
        sig = Signals(kind, state.repairs, state.retries, state.widen, self.cfg.max_repairs, agreement, same_error_twice,
                      state.overflow, state.decomposed, needs_resolved, status, confidence)
        act = decide(sig)
        self.log(f"    router: {kind} conf={confidence:.2f} -> {act.value}")
        if act == Action.REPAIR:
            state.repairs += 1
            self._go(state, Phase.REPAIR, kind)
        elif act == Action.RETRY:
            state.retries += 1
            state.temp_bump = min(0.4, state.temp_bump + 0.15)
            self._go(state, Phase.PROPOSE, "resample")
        elif act == Action.WIDEN:
            state.widen += 1
            self._go(state, Phase.PACK, f"widen={state.widen}")
        elif act == Action.DECOMPOSE:
            self._decompose(state, 0)
        else:
            env = status in ENVIRONMENT_STATUSES and kind != "coverage"
            self._go(state, Phase.ESCALATE, f"environment problem: {kind} {status}" if env else kind)

    def _repair(self, state: TaskState, depth: int):
        """Feedback is sized from the window that is actually left (not a fixed 2,600 chars); nothing is dropped
        silently: shortened parts keep head+tail, say how much was omitted and carry the evidence id of the full text."""
        a = state.last_failed
        parts, ids = [], []
        for v in a.verdicts:
            if v.failed:
                body = v.summary + (f"\n{v.detail}" if v.detail else "")
                if v.raw and len(v.raw) > len(v.detail or ""):
                    ids.append(self.evidence.put("verifier", f"{state.subtask.id}/{v.name}", v.raw))
                    body += f"\n[complete {v.name} output stored as {ids[-1]}]"
                parts.append((v.name, body, 4 if v.name in ("tests", "contracts") else 3))
        if a.diff:
            parts.append(("your diff", a.diff, 1))
        sys_toks = 450                                      # SYSTEM prompt of the propose/repair call
        left = self.cfg.num_ctx - (state.pack.tokens if state.pack else self.cfg.pack_budget) - sys_toks - self.cfg.gen_reserve - 300
        budget = max(2600, int(left * 3.4))
        state.feedback, eid = fit_feedback(parts, budget, self.evidence, f"{state.subtask.id}/repair")
        self._go(state, Phase.PROPOSE, "repair prompt" + (f" (feedback trimmed, full text {eid})" if eid else ""))

    def _decompose(self, state: TaskState, depth: int):
        state.decomposed = True
        subs = self.decomposer.split(state.subtask, state.targets) if depth < 1 and "." not in state.subtask.id else []
        if not subs:
            if state.overflow and state.pack is not None:   # one oversized symbol cannot be split: use the windowed pack
                return self._go(state, Phase.PROPOSE, "cannot split; proposing on the windowed pack")
            return self._go(state, Phase.ESCALATE, "cannot decompose further")
        self.log(f"    decomposing into {len(subs)} subtasks")
        for s in subs:
            child = self._execute(s, depth + 1)
            state.children.append(child)
            if child.phase != Phase.DONE:
                return self._go(state, Phase.ESCALATE, f"child {s.id} failed")
        self._go(state, Phase.DONE, "children verified")

    def _escalate(self, state: TaskState, depth: int):
        d = self.cfg.state_dir / "handoffs"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{self.run_id}-{state.subtask.id}.md"
        a = state.last_failed
        lines = [f"# NSOH handoff: {state.subtask.title}", f"\n## Goal\n{state.subtask.goal}",
                 f"\n## Why escalated\nHistory: {' '.join(state.history)}",
                 "\n## Attempts"] + [f"- #{x.n} [{x.failure_kind or 'pass'}] {x.error_sig}" for x in state.attempts]
        if a:
            lines += ["\n## Best failed attempt: verifier feedback"] + [f"[{v.name}] {v.summary}\n{v.detail}" for v in a.verdicts if v.failed]
            lines += ["\n## Its diff", "```diff", clip(a.diff, 4000), "```"]
        if state.pack:
            lines += ["\n## Context pack that was given to the small model", state.pack.text]
        write_text(p, "\n".join(lines))
        state.handoff = str(p)
        self._go(state, Phase.FAILED, f"handoff written: {p.name}")
