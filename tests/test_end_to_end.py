import pytest

from conftest import GOOD_EDIT, SYNTAX_EDIT, WRONG_EDIT

from nsoh.config import HarnessConfig
from nsoh.llm.client import ScriptedLLM
from nsoh.orchestrator.machine import Orchestrator
from nsoh.orchestrator.state import Phase, Subtask

ST = Subtask("t1", "fix add", "Fix add() so it returns the sum of a and b", symbols=["pkg/core.py::add"])


def run(toy, script, **kw):
    cfg = HarnessConfig.load(toy, n_samples=kw.pop("n", 2), **kw)
    llm = ScriptedLLM(script)
    rep = Orchestrator(cfg, llm, log=lambda *_: None).run(ST.goal, subtasks=[ST])
    return rep, llm


def test_best_of_n_picks_the_verified_sample(toy):
    rep, _ = run(toy, [SYNTAX_EDIT, GOOD_EDIT])
    t = rep.tasks[0]
    assert rep.ok and t.phase == Phase.DONE and len(t.attempts) == 2
    assert [a.ok for a in t.attempts] == [False, True] and t.attempts[0].failure_kind == "syntax"
    assert "return a + b" in rep.patch and "tests" in t.attempts[1].ran
    assert "return a - b" in (toy / "pkg/core.py").read_text()          # repo untouched without --apply


def test_apply_flag_writes_verified_patch(toy):
    cfg = HarnessConfig.load(toy, n_samples=1)
    rep = Orchestrator(cfg, ScriptedLLM([GOOD_EDIT]), log=lambda *_: None).run(ST.goal, apply=True, subtasks=[ST])
    assert rep.ok and rep.applied and "return a + b" in (toy / "pkg/core.py").read_text()


def test_repair_loop_uses_compressed_feedback(toy):
    rep, llm = run(toy, [WRONG_EDIT, GOOD_EDIT], n=1)
    t = rep.tasks[0]
    assert rep.ok and t.repairs == 1
    repair_prompts = [c["messages"][1]["content"] for c in llm.calls if "PREVIOUS ATTEMPT FAILED" in c["messages"][1]["content"]]
    assert repair_prompts and "test_add" in repair_prompts[0]


def test_noop_widen_then_escalate_with_handoff(toy):
    rep, _ = run(toy, [{"analysis": "need more", "edits": [], "needs": ["Calculator.total"]}], n=1)
    t = rep.tasks[0]
    assert not rep.ok and t.phase == Phase.FAILED and t.widen >= 1 and "pkg/core.py::Calculator.total" in t.extra_ids
    assert t.handoff and "NSOH handoff" in open(t.handoff).read()


def test_duplicate_failed_patch_not_retried(toy):
    rep, llm = run(toy, [WRONG_EDIT], n=2, max_repairs=2)
    t = rep.tasks[0]
    assert not rep.ok and len(t.attempts) == 1           # identical failed patch is never re-evaluated


def test_orchestrator_cleans_sandbox_when_setup_fails(toy, monkeypatch):
    cfg = HarnessConfig.load(toy)
    orch = Orchestrator(cfg, ScriptedLLM([]), log=lambda *_: None)

    def fail_reindex():
        raise RuntimeError("index failed")

    monkeypatch.setattr(orch, "_reindex", fail_reindex)
    sandbox_path = cfg.state_dir / "sandboxes" / orch.run_id
    with pytest.raises(RuntimeError, match="index failed"):
        orch.run(ST.goal, subtasks=[ST])
    assert not sandbox_path.exists()


def test_best_of_n_never_accepts_only_noop_samples(toy):
    noop = {
        "edits": [{"file": "pkg/core.py", "search": "    return a - b",
                   "replace": "    return a - b"}],
        "title": "no-op",
        "confidence": 0.99,
    }
    rep, _ = run(toy, [noop], n=1)
    attempt = rep.tasks[0].attempts[0]
    assert not rep.ok
    assert rep.tasks[0].phase == Phase.FAILED
    assert not rep.patch
    assert not attempt.ok
    assert attempt.failure_kind == "noop"
    assert "no-op" in attempt.verdicts[0].summary.lower()


def test_best_of_n_prefers_passed_tests_over_higher_confidence_weak_edit(toy):
    from nsoh.verify.base import Verdict

    class StrengthVerifier:
        name = "tests"
        cost = 1

        def run(self, ctx):
            proposed = "\n".join(new or "" for _old, new in ctx.changes.values())
            if "return a + b" in proposed:
                return Verdict("tests", True, summary="targeted tests passed")
            return Verdict("tests", False, blocking=False, skipped=True, status="SKIPPED",
                           summary="no tests executed for cosmetic edit")

    weak = {
        "edits": [{"file": "pkg/core.py", "search": "    return a - b",
                   "replace": "    return a - b  # cosmetic"}],
        "title": "cosmetic change",
        "confidence": 0.99,
    }
    strong = {
        "edits": [{"file": "pkg/core.py", "search": "    return a - b",
                   "replace": "    return a + b"}],
        "title": "actual fix",
        "confidence": 0.10,
    }
    cfg = HarnessConfig.load(toy, n_samples=2)
    rep = Orchestrator(cfg, ScriptedLLM([weak, strong]), log=lambda *_: None,
                       verifiers=[StrengthVerifier()]).run(ST.goal, subtasks=[ST])
    task = rep.tasks[0]
    assert rep.ok and task.phase == Phase.DONE
    assert [attempt.ok for attempt in task.attempts] == [True, True]
    assert task.attempts[0].ran == []
    assert task.attempts[1].ran == ["tests"]
    assert "return a + b" in rep.patch
    assert "cosmetic" not in rep.patch
