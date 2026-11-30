from nsoh.index.graph import CodeGraph
from nsoh.index.store import Index
from nsoh.index.repomap import render_repo_map


def build(toy):
    idx = Index(toy, toy / ".nsoh" / "i.db")
    idx.update()
    return idx, CodeGraph(idx)


def test_symbols_and_incremental(toy):
    idx, g = build(toy)
    assert "pkg/core.py::Calculator.total" in idx.symbols
    assert idx.symbols["pkg/core.py::add"].params == [{"name": "a", "kind": "pos", "default": False}, {"name": "b", "kind": "pos", "default": False}]
    (toy / "pkg/core.py").write_text((toy / "pkg/core.py").read_text() + "\n\ndef extra():\n    return 1\n")
    st = idx.update()
    assert st["reindexed"] == 1 and "pkg/core.py::extra" in idx.symbols


def test_resolution_prefers_imports_and_self(toy):
    idx, g = build(toy)
    assert "pkg/core.py::add" in g.callees("pkg/core.py::Calculator.total")      # same-file name
    assert "pkg/core.py::add" in g.callees("pkg/util.py::double")                 # relative import
    assert "pkg/old.py::add" not in g.callees("pkg/util.py::double")              # homonym not confused
    assert "pkg/core.py::Calculator.total" in g.callees("pkg/core.py::Calculator.mean")   # self.method


def test_reachability_and_tests(toy):
    idx, g = build(toy)
    rows = {r["symbol"]: r["status"] for r in g.reach_report("add")}
    assert rows["pkg/core.py::add"] == "production-reachable"        # re-exported by package __init__
    assert rows["pkg/old.py::add"] == "unreachable"
    assert g.tests_for(["pkg/core.py::add"]) == ["tests/test_core.py"]


def test_repo_map_budget(toy):
    idx, g = build(toy)
    m = render_repo_map(g, 120)
    assert "pkg/core.py" in m and len(m) < 120 * 5
