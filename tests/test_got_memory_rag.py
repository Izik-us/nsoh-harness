import pytest

from nsoh.index.graph import CodeGraph
from nsoh.index.store import Index
from nsoh.memory.ledger import FactLedger
from nsoh.memory.semantic import SemanticMemory
from nsoh.reasoning.got import ThoughtGraph
from nsoh.retrieval.hybrid import Searcher
from nsoh.retrieval.structured import StructuredRAG


def test_graph_of_thought_dynamics():
    g = ThoughtGraph("find why mean is wrong")
    h1 = g.add("hypothesis", "total() double counts items", step=1)
    h2 = g.add("hypothesis", "add() has the wrong operator", score=0.7, step=1)
    assert g.add("hypothesis", "total double counts items", step=2) is h1       # near-duplicate merged
    assert g.focus() is h2                                                      # highest score first
    child = g.add("action", "read add()", [h1.id], step=1)
    g.evidence(h1.id, "refutes", "total sums correctly given add", 2, source=2)
    g.evidence(h1.id, "refutes", "tests of total isolate add", 3, source=3)
    assert h1.status == "refuted" and child.status == "blocked"                 # refutation cascades
    with pytest.raises(ValueError):
        g.evidence(h2.id, "supports", "no source", 3, source=9)                  # provenance enforced
    errs = g.apply_ops([{"op": "evidence", "id": h2.id, "stance": "supports", "text": "a - b seen", "source": 3},
                        {"op": "status", "id": "zzz", "status": "done"}], 3)
    assert len(errs) == 1 and h2.score == 0.7 and h2.status == "open"       # a rejected batch is atomic
    assert g.apply_ops([{"op": "evidence", "id": h2.id, "stance": "supports", "text": "a - b seen", "source": 3}], 3) == []
    assert h2.score == pytest.approx(0.9) and h2.status == "supported"
    g.apply_ops([{"op": "evidence", "id": h2.id, "stance": "supports", "text": "a - b seen", "source": 3}], 3)
    assert h2.score == pytest.approx(0.9)                                  # exact duplicate evidence is idempotent
    r = g.render()
    assert "REFUTED (do not revisit)" in r and "SUPPORTED" in r and r.startswith("GOAL:")


def test_graph_budget_eviction():
    g = ThoughtGraph("x")
    for i in range(60):
        g.add("result", f"unique fact number {i} about topic{i * 7}", step=i)
    assert len(g.nodes) <= ThoughtGraph.MAX_NODES


def test_graph_batch_rejects_bad_parent_without_partial_mutation():
    g = ThoughtGraph("goal")
    before = g.to_json()
    errors = g.apply_ops([{"op": "add", "kind": "hypothesis", "text": "invalid score", "score": True}], 1)
    assert errors and g.to_json() == before
    errors = g.apply_ops([{"op": "add", "kind": "hypothesis", "text": "valid first node"},
                          {"op": "add", "kind": "action", "text": "bad parent", "parent": "missing"}], 1)
    assert errors and "atomically" in errors[0]
    assert g.to_json() == before
    assert g.apply_ops([{"op": "remove", "id": "h1"}], 1)[0].find("unknown graph op") >= 0


def test_graph_focus_placeholder_resolves_for_add_evidence_and_status():
    g = ThoughtGraph("goal")
    focus = g.add("hypothesis", "focus hypothesis", score=0.9, step=1)
    assert g.apply_ops([{"op": "add", "kind": "action", "text": "work on focus",
                         "parent": "FOCUS"}], 1) == []
    child = next(node for node in g.nodes.values() if node.text == "work on focus")
    assert child.parents == [focus.id]
    assert g.apply_ops([{"op": "evidence", "id": "FOCUS", "stance": "supports",
                         "text": "focus evidence", "source": 1}], 1) == []
    assert g.apply_ops([{"op": "status", "id": "FOCUS", "status": "done"}], 1) == []
    assert focus.status == "supported"
    assert child.status == "done"


def test_ledger_staleness_and_semantic(toy):
    idx = Index(toy, toy / ".nsoh" / "i.db")
    idx.update()
    led = FactLedger()
    led.add("add is defined in core", "step 1", {"pkg/core.py": idx.files["pkg/core.py"].sha})
    led.add("util has double", "step 2", {"pkg/util.py": idx.files["pkg/util.py"].sha})
    (toy / "pkg/core.py").write_text((toy / "pkg/core.py").read_text() + "\n# changed\n")
    idx.update()
    assert led.invalidate(idx) == 1
    assert [f.text for f in led.relevant("add double")] == ["util has double"]
    assert "invalidated" in led.render("add")
    sm = SemanticMemory(toy / ".nsoh" / "s.db")
    sm.add("Never edit pkg/old.py: legacy")
    sm.add("Calculator.mean divides by len")
    assert sm.recall("legacy old module")[0].startswith("Never edit")


def test_structured_rag(toy):
    idx = Index(toy, toy / ".nsoh" / "i.db")
    idx.update()
    g = CodeGraph(idx)
    rag = StructuredRAG(idx, g, Searcher(idx))
    text, ids = rag.execute({"symbols": ["Calculator.total", "Hallucinated.thing"], "queries": ["double a number"],
                             "expand": [{"symbol": "pkg/core.py::add", "rel": "callers"}]}, 800)
    assert "Calculator.total" in text and "called by" in text and "Hallucinated" not in text
    assert "pkg/util.py::double" in ids                                           # reached via callers expansion
    assert rag.communities() and "key symbols" in rag.overview("calculator total mean")
    assert rag.default_plan("fix Calculator.mean now")["symbols"] == ["Calculator.mean"]
