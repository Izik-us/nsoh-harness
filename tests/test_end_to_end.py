import pytest
from conftest import GOOD_EDIT, SYNTAX_EDIT, WRONG_EDIT

from nsoh.llm.client import ScriptedLLM
from nsoh.orchestrator.machine import Orchestrator
from nsoh.orchestrator.state import Phase, Subtask
from nsoh.utilities.config import HarnessConfig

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
