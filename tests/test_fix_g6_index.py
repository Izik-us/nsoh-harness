"""Regression tests for the index, graph, retrieval and reasoning fixes (fixes.md 4.1, 4.2, 5.1-5.4, 5.6, 5.7,
10.5 step 4 and Part 12 items 5, 6, 10, 11, 12)."""
import json
import sqlite3
import textwrap

import pytest

from nsoh.index.graph import CodeGraph
from nsoh.index.spec import SpecReport, check_snippet
from nsoh.index.store import Index
from nsoh.index.symbols import index_source
from nsoh.memory.ledger import FactLedger
from nsoh.reasoning.got import ThoughtGraph
from nsoh.retrieval.hybrid import Searcher, query_tokens
from nsoh.retrieval.structured import StructuredRAG


def make_repo(root, files):
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body).lstrip("\n"))
    (root / ".nsoh").mkdir(exist_ok=True)
    return root


def build(root):
    idx = Index(root, root / ".nsoh" / "i.db")
    idx.update()
    return idx, CodeGraph(idx)


# ---------------------------------------------------------------- 4.1
def test_self_referential_aliases_do_not_crash_graph(tmp_path):
    make_repo(tmp_path, {"m.py": """
        import os
        foo = foo.bar
        A = B
        B = A
        class K(A):
            pass
        def f():
            return A.x + foo.y + K().go()
    """})
    idx, g = build(tmp_path)
    assert "m.py::foo" not in idx.symbols            # alias referring to itself is skipped at index time
    assert g.deref("m.py::A") == "m.py::A"           # cycle reported as unresolved (the alias itself)
    assert "m.py::f" in idx.symbols


def test_graph_build_isolates_unexpected_errors_per_file(tmp_path, monkeypatch):
    make_repo(tmp_path, {"a.py": "def a():\n    return b()\n", "b.py": "def b():\n    return 1\n",
                         "c.py": "from b import b\ndef c():\n    return b()\n"})
    idx = Index(tmp_path, tmp_path / ".nsoh" / "i.db")
    idx.update()
    orig = CodeGraph._resolve

    def boom(self, s, ref, seen=None):
        if s.file == "a.py":
            raise RuntimeError("bad file")
        return orig(self, s, ref, seen)

    monkeypatch.setattr(CodeGraph, "_resolve", boom)
    g = CodeGraph(idx)
    assert any("a.py" in w for w in g.warnings)
    assert "b.py::b" in g.callees("c.py::c")


# ---------------------------------------------------------------- 4.2
def test_pathological_files_are_recorded_not_fatal(tmp_path):
    make_repo(tmp_path, {"ok.py": "def fine():\n    return 1\n"})
    (tmp_path / "deep.py").write_text("x = " + "+".join(["a"] * 50000) + "\n")
    (tmp_path / "deeper.py").write_text("x = " + "-" * 200000 + "1\n")
    nb = {"nbformat": 4, "nbformat_minor": 5, "metadata": {},
          "cells": [{"cell_type": ["code"], "metadata": {}, "source": ""}]}
    (tmp_path / "bad.ipynb").write_text(json.dumps(nb))
    (tmp_path / "nested.ipynb").write_text('{"cells": ' + "[" * 100000 + "]" * 100000 + "}")
    idx = Index(tmp_path, tmp_path / ".nsoh" / "i.db")
    st = idx.update()
    assert "ok.py::fine" in idx.symbols
    errs = " ".join(st["parse_errors"])
    assert "deep.py" in errs and "deeper.py" in errs
    lerrs = " ".join(st["language_errors"])
    assert "bad.ipynb" in lerrs and "nested.ipynb" in lerrs


def test_index_source_catches_value_and_recursion_errors():
    assert index_source("d.py", "x = " + "+".join(["a"] * 50000)).error
    assert index_source("n.py", "x = 1\x00\n").error


def test_index_update_isolates_unexpected_errors(tmp_path, monkeypatch):
    make_repo(tmp_path, {"ok.py": "def fine():\n    return 1\n", "bad.py": "def bad():\n    return 2\n"})
    from nsoh.index import store
    orig = store.index_source

    def boom(rel, src):
        if rel == "bad.py":
            raise KeyError("unexpected")
        return orig(rel, src)

    monkeypatch.setattr(store, "index_source", boom)
    idx = Index(tmp_path, tmp_path / ".nsoh" / "i.db")
    st = idx.update()
    assert "ok.py::fine" in idx.symbols and any("bad.py" in e for e in st["parse_errors"])


def test_index_schema_version_rebuilds_stale_cache(tmp_path):
    make_repo(tmp_path, {"ok.py": "def fine():\n    return 1\n"})
    db = tmp_path / ".nsoh" / "i.db"
    idx = Index(tmp_path, db)
    idx.update()
    idx.close()
    con = sqlite3.connect(str(db))
    con.execute("UPDATE meta SET value='0' WHERE key='schema'")
    con.execute("UPDATE files SET data='{}'")       # an old cache entry this version cannot read
    con.commit()
    con.close()
    idx = Index(tmp_path, db)
    st = idx.update()
    assert st["reindexed"] == 1 and "ok.py::fine" in idx.symbols


# ---------------------------------------------------------------- 5.1
LIB = '''
    def add(a, b):
        return a + b
'''
APP = '''
    import mypkg.core

    def total(xs):
        t = 0
        for x in xs:
            t = mypkg.core.add(t, x)
        return t
'''
TEST = '''
    from mypkg.app import total

    def test_total():
        assert total([1, 2]) == 3
'''


@pytest.mark.parametrize("prefix", ["", "src/"])
def test_source_layout_resolves_like_flat_layout(tmp_path, prefix):
    make_repo(tmp_path, {f"{prefix}mypkg/__init__.py": "", f"{prefix}mypkg/core.py": LIB,
                         f"{prefix}mypkg/app.py": APP, "tests/test_app.py": TEST})
    idx, g = build(tmp_path)
    core, app = f"{prefix}mypkg/core.py::add", f"{prefix}mypkg/app.py::total"
    assert app in g.callers(core)                    # dotted import + fully qualified call
    assert "tests/test_app.py::test_total" in g.callers(app)
    assert g.tests_for([core]) == ["tests/test_app.py"]
    if prefix:
        assert "src" in g.source_roots


def test_source_root_from_packaging_config(tmp_path):
    make_repo(tmp_path, {"pyproject.toml": '[tool.setuptools.packages.find]\nwhere = ["lib"]\n',
                         "lib/mypkg/__init__.py": "", "lib/mypkg/core.py": LIB,
                         "lib/mypkg/app.py": APP, "tests/test_app.py": TEST})
    idx, g = build(tmp_path)
    assert "lib" in g.source_roots
    assert g.tests_for(["lib/mypkg/core.py::add"]) == ["tests/test_app.py"]


def test_test_env_includes_source_roots(tmp_path):
    from types import SimpleNamespace

    from nsoh.verify import checks
    make_repo(tmp_path, {"src/mypkg/__init__.py": "", "src/mypkg/core.py": LIB,
                         "src/mypkg/app.py": APP, "tests/test_app.py": TEST})
    idx, g = build(tmp_path)
    seen = {}

    def fake_run_shell(command, cwd, timeout, env=None, **kw):
        seen["env"] = env
        return SimpleNamespace(rc=0, output="")

    ctx = SimpleNamespace(root=tmp_path, graph=g, cfg=SimpleNamespace(test_timeout=5), input_broker=None)
    orig = checks.run_shell
    checks.run_shell = fake_run_shell
    try:
        checks.TestVerifier()._pytest(ctx, [])
    finally:
        checks.run_shell = orig
    assert str(tmp_path / "src") in seen["env"]["PYTHONPATH"].split(__import__("os").pathsep)


# ---------------------------------------------------------------- 5.2
def test_find_requires_name_boundary_and_rejects_empty(toy):
    idx, _ = build(toy)
    assert idx.find("") == []
    assert idx.find("otal") == []                    # partial word no longer matches Calculator.total
    assert idx.find("dd") == []
    assert [s.id for s in idx.find("Calculator.total")] == ["pkg/core.py::Calculator.total"]
    assert [s.id for s in idx.find("core.py::Calculator.total")] == ["pkg/core.py::Calculator.total"]
    assert [s.id for s in idx.find("pkg/core.py:add")] == ["pkg/core.py::add"]


# ---------------------------------------------------------------- 5.3
def test_stop_word_goal_still_searches(tmp_path):
    make_repo(tmp_path, {"store.py": """
        class Store:
            def update(self, key, value):
                return key

            def add(self, item):
                return item
    """})
    idx, _ = build(tmp_path)
    s = Searcher(idx)
    assert query_tokens("fix the update method")
    for goal in ("fix the update method", "add a method", "update class"):
        assert s.query(goal, 5), goal


def test_test_filter_applies_before_cut_and_on_word_boundary(tmp_path):
    tests = "\n".join(f"def test_parse_config_{i}():\n    parse_config = {i}\n    return parse_config\n" for i in range(12))
    make_repo(tmp_path, {"tests/test_cfg.py": tests, "cfg.py": "def parse_config(path):\n    return path\n"})
    idx, _ = build(tmp_path)
    s = Searcher(idx)
    ids = [i for i, _ in s.query("parse config", 1)]
    assert ids == ["cfg.py::parse_config"]
    ids = [i for i, _ in s.query("use the latest parse config", 1)]   # 'latest' is not the word test
    assert ids == ["cfg.py::parse_config"]
    assert any(idx.symbols[i].is_test for i, _ in s.query("test parse config", 5))


# ---------------------------------------------------------------- 5.4
def test_oversized_single_function_reaches_the_model(tmp_path):
    from nsoh.llm.client import ScriptedLLM
    from nsoh.orchestrator.machine import Orchestrator
    from nsoh.orchestrator.state import Subtask
    from nsoh.utilities.config import HarnessConfig
    body = "\n".join(f"    v{i} = x + {i}" for i in range(400))
    make_repo(tmp_path, {"big.py": f"def big(x):\n{body}\n    return x\n"})
    cfg = HarnessConfig.load(tmp_path, n_samples=1, pack_budget=1500, max_steps=6)
    llm = ScriptedLLM([{"analysis": "nothing", "edits": []}])
    st = Subtask("t1", "fix big", "Fix big so it returns v399", symbols=["big.py::big"])
    Orchestrator(cfg, llm, log=lambda *_: None).run(st.goal, subtasks=[st])
    edit_calls = [c for c in llm.calls if c["schema"] and "edits" in json.dumps(c["schema"])]
    assert edit_calls
    prompt = edit_calls[0]["messages"][-1]["content"]
    assert "read_symbol" not in prompt                # batch pipeline has no such tool


# ---------------------------------------------------------------- 5.6
def test_quoted_console_script_is_entry_point(tmp_path):
    make_repo(tmp_path, {
        "pyproject.toml": '[project]\nname = "x"\n[project.scripts]\nmytool = "mypkg.cli:main"\n'
                          '[project.entry-points."x.plugins"]\nplug = "mypkg.plug:hook"\n',
        "mypkg/__init__.py": "", "mypkg/cli.py": "def main():\n    return helper()\n\ndef helper():\n    return 1\n",
        "mypkg/plug.py": "def hook():\n    return 2\n",
    })
    idx, g = build(tmp_path)
    ents = g.entry_points(False)
    assert "mypkg/cli.py::main" in ents and "mypkg/plug.py::hook" in ents
    assert g.reach_report("helper")[0]["status"] == "production-reachable"


def test_entry_point_regex_fallback_accepts_quotes(tmp_path, monkeypatch):
    import nsoh.index.graph as graph_mod
    monkeypatch.setattr(graph_mod, "tomllib", None)
    make_repo(tmp_path, {"pyproject.toml": '[project.scripts]\nmytool = "mypkg.cli:main"\n',
                         "mypkg/__init__.py": "", "mypkg/cli.py": "def main():\n    return 1\n"})
    idx, g = build(tmp_path)
    assert "mypkg/cli.py::main" in g.entry_points(False)


# ---------------------------------------------------------------- 5.7
def test_got_does_not_merge_negations():
    g = ThoughtGraph("goal")
    a = g.add("hypothesis", "the cache is invalidated after writes", step=1)
    b = g.add("hypothesis", "the cache is not invalidated after writes", step=1)
    assert a is not b


def test_got_eviction_keeps_refuted_stub_and_protects_targets():
    g = ThoughtGraph("goal")
    h = g.add("hypothesis", "the parser drops trailing whitespace", step=1)
    g.evidence(h.id, "refutes", "parser keeps whitespace in sample", 2, source=2)
    g.evidence(h.id, "refutes", "unit test shows whitespace kept", 3, source=3)
    assert h.status == "refuted"
    for i in range(80):
        g.add("result", f"unique observation number {i} about region{i * 13}", step=4 + i)
    assert "parser drops trailing whitespace" in g.render()   # refutation record survives eviction


def test_got_full_graph_still_accepts_additions():
    g = ThoughtGraph("goal")
    for i in range(ThoughtGraph.MAX_NODES + 10):
        g.add("hypothesis", f"distinct hypothesis {i} concerning module{i * 7} behaviour{i * 3}", step=1)
    assert len([n for n in g.nodes.values() if n.kind == "hypothesis"]) == ThoughtGraph.MAX_NODES + 10


def test_got_evidence_never_evicts_its_hypothesis():
    g = ThoughtGraph("goal")
    h = g.add("hypothesis", "target hypothesis", step=1)
    g.set_status(h.id, "done")                        # completed: the only eviction candidate
    while len(g.nodes) < ThoughtGraph.MAX_NODES:
        g.add("hypothesis", f"open hypothesis {len(g.nodes)} about region{len(g.nodes) * 13}", step=2)
    g.evidence(h.id, "supports", "evidence for the done hypothesis", 2, source=1)
    assert h.id in g.nodes
    g.add("action", "follow up on the done hypothesis", [h.id], step=3)   # parent of the node being added
    assert h.id in g.nodes


def test_got_status_op_cannot_claim_support_without_evidence():
    g = ThoughtGraph("goal")
    h = g.add("hypothesis", "an unproven claim", step=1)
    errs = g.apply_ops([{"op": "status", "id": h.id, "status": "supported"}], 2)
    assert errs and h.status == "open"
    assert g.apply_ops([{"op": "status", "id": h.id, "status": "done"}], 2) == []
    h2 = g.add("hypothesis", "a second claim", step=1)
    g.evidence(h2.id, "supports", "seen in output", 2, source=1)
    assert g.apply_ops([{"op": "status", "id": h2.id, "status": "supported"}], 2) == []


# ---------------------------------------------------------------- 10.5 step 4
def test_index_parses_each_adapter_file_once(tmp_path, monkeypatch):
    from nsoh.adapters.polyglot import JavaScriptAdapter
    make_repo(tmp_path, {"app.js": "export function total(xs) { return xs.length; }\n"})
    calls = []
    orig = JavaScriptAdapter.parse

    def counting(self, path, text):
        calls.append(path)
        return orig(self, path, text)

    monkeypatch.setattr(JavaScriptAdapter, "parse", counting)
    idx = Index(tmp_path, tmp_path / ".nsoh" / "i.db")
    idx.update()
    assert len(calls) == 1 and [s.name for s in idx.language_symbols["app.js"]] == ["total"]


# ---------------------------------------------------------------- 12.5
def test_spec_check_resolves_inherited_constructor(tmp_path):
    make_repo(tmp_path, {"mypkg/__init__.py": "", "mypkg/m.py": """
        class Base:
            def __init__(self, width, height=1):
                self.width = width

        class Child(Base):
            pass

        from external import Thing

        class Other(Thing):
            pass
    """})
    idx, g = build(tmp_path)
    rep = SpecReport()
    check_snippet("from mypkg.m import Child, Other\nChild(width=2, height=3)\nOther(anything=1)\n", idx, g, rep, "s")
    assert not [f for f in rep.findings if f.severity == "error"], rep.findings
    rep = SpecReport()
    check_snippet("from mypkg.m import Child\nChild(depth=2)\n", idx, g, rep, "s")
    assert any(f.kind == "snippet-kwarg" for f in rep.findings)


# ---------------------------------------------------------------- 12.6
def test_structured_tests_expansion_returns_test_functions(toy):
    idx, g = build(toy)
    rag = StructuredRAG(idx, g, Searcher(idx))
    text, ids = rag.execute({"symbols": [], "queries": [],
                             "expand": [{"symbol": "pkg/core.py::add", "rel": "tests"}]}, 2000)
    assert "tests/test_core.py::test_add" in ids


# ---------------------------------------------------------------- 12.10
def test_repeated_definitions_merge_ranges():
    src = textwrap.dedent('''
        class P:
            @property
            def x(self):
                return self._x

            @x.setter
            def x(self, v):
                self._x = v
    ''').lstrip("\n")
    fi = index_source("p.py", src)
    xs = [s for s in fi.symbols if s.qualname == "P.x"]
    assert len(xs) == 1 and xs[0].lineno == 2 and xs[0].end_lineno == 8


# ---------------------------------------------------------------- 12.11
class _FlakyEmbedLLM:
    embed_model = "m1"

    def __init__(self, fail_first=True):
        self.n, self.fail_first = 0, fail_first

    def embed(self, texts):
        self.n += 1
        if self.fail_first and self.n == 1:
            return None
        return [[1.0, float(len(t))] for t in texts]


def test_failed_embedding_batch_does_not_disable_dense(tmp_path):
    body = "\n".join(f"def func_{i}(x):\n    return x + {i}\n" for i in range(40))
    make_repo(tmp_path, {"m.py": body})
    idx, _ = build(tmp_path)
    db = tmp_path / ".nsoh" / "emb.db"
    s = Searcher(idx, _FlakyEmbedLLM(), use_embeddings=True, db_path=db)
    assert s._vecs and not s.db.in_transaction
    assert len(s._vecs) == 40 - 32                     # second batch kept even though the first failed
    s2 = Searcher(idx, type("L", (_FlakyEmbedLLM,), {"embed_model": "m2"})(fail_first=False),
                  use_embeddings=True, db_path=db)
    assert len(s2._vecs) == 40                          # vectors keyed by embedding model: all recomputed


# ---------------------------------------------------------------- 12.12
def test_ledger_requires_overlap_and_recency_is_secondary():
    led = FactLedger(cap=5000)
    led.add("parser handles unicode input", "s1")
    for i in range(3000):
        led.add(f"filler fact number {i}", "s")
    led.add("parser config lives in settings", "s2")
    got = [f.text for f in led.relevant("parser unicode", 5)]
    assert got[0] == "parser handles unicode input"
    assert all("filler" not in t for t in got)
    assert len(led.relevant("", 3)) == 3                # an empty query still lists recent facts


# ---------------------------------------------------------------- 4.2b native-stack safety (Python 3.10 on Windows)
# CPython 3.10 on Windows can overflow the NATIVE stack inside ast.parse for a very deep syntax tree and kill the whole
# process; no exception handler can catch that. The harness must therefore refuse such source BEFORE parsing it. These
# tests prove the parser is never reached, so they protect every platform even where the crash cannot be reproduced.
PATHOLOGICAL = {
    "binary-chain": "x = " + "+".join(["a"] * 50000) + "\n",
    "unary-chain": "x = " + "-" * 200000 + "1\n",
    "not-chain": "x = " + "not " * 5000 + "a\n",
    "power-chain": "x = " + "**".join(["a"] * 5000) + "\n",
    "attribute-chain": "x = a" + ".b" * 20000 + "\n",
    "call-chain": "x = f" + "()" * 20000 + "\n",
    "subscript-chain": "x = a" + "[0]" * 20000 + "\n",
    "ternary-chain": "x = " + "a if b else " * 3000 + "c\n",
    "lambda-chain": "x = " + "lambda: " * 5000 + "1\n",
    "multiline-chain": "x = (\n" + "    a +\n" * 5000 + "    a)\n",
}


@pytest.mark.parametrize("name", sorted(PATHOLOGICAL))
def test_pathological_source_never_reaches_the_native_parser(name, monkeypatch):
    import ast

    def forbidden(*a, **k):
        raise AssertionError("ast.parse was called on pathological source")
    monkeypatch.setattr(ast, "parse", forbidden)
    fi = index_source("p.py", PATHOLOGICAL[name])
    assert fi.error and "too complex" in fi.error and fi.symbols == []


def test_complexity_guard_covers_every_parse_site(tmp_path, monkeypatch):
    import ast

    from nsoh.adapters.python_adapter import PythonAdapter
    from nsoh.index.spec import SpecReport, check_snippet
    from nsoh.verify.checks import _call_shapes
    monkeypatch.setattr(ast, "parse", lambda *a, **k: (_ for _ in ()).throw(AssertionError("parser reached")))
    bad = PATHOLOGICAL["binary-chain"]
    res = PythonAdapter().parse(tmp_path / "p.py", bad)
    assert not res.ok and "too complex" in " ".join(res.diagnostics)
    assert _call_shapes(bad, "f", "g") is None
    make_repo(tmp_path, {"ok.py": "def fine():\n    return 1\n"})
    idx = Index(tmp_path, tmp_path / ".nsoh" / "i.db")
    idx.update()
    rep = SpecReport()
    check_snippet(bad, idx, CodeGraph(idx), rep, "doc")
    assert any(f.kind == "snippet-syntax" for f in rep.findings)


def test_pathological_file_does_not_stop_the_rest_of_the_index(tmp_path):
    make_repo(tmp_path, {"ok.py": "def fine():\n    return 1\n"})
    (tmp_path / "huge.py").write_text(PATHOLOGICAL["binary-chain"])
    (tmp_path / "also_ok.py").write_text("def other():\n    return 2\n")
    idx = Index(tmp_path, tmp_path / ".nsoh" / "i.db")
    st = idx.update()
    assert "ok.py::fine" in idx.symbols and "also_ok.py::other" in idx.symbols
    assert any("huge.py" in e and "too complex" in e for e in st["parse_errors"])


def test_ordinary_and_large_but_flat_code_is_not_rejected():
    from nsoh.utilities.pysafe import (
        MAX_TREE_DEPTH,
        check_complexity,
        tree_depth_estimate,
    )
    flat_list = "T = [\n" + "".join(f"    ({i}, 'name{i}', {i} * 2 + 1),\n" for i in range(20000)) + "]\n"
    flat_bools = "ok = (\n" + " and\n".join(["a"] * 5000) + ")\n"
    flat_compare = "ok = " + " < ".join(["a"] * 2000) + "\n"
    banner = "# " + "-" * 5000 + "\nS = '" + "-" * 5000 + "'\nL = '=' * 80\nx = a - -b\n"
    fluent = "x = df" + ".filter(a)" * 40 + "\nd = {'k': lambda v: v + 1, 'j': lambda v: v - 1}\n"
    for src in (flat_list, flat_bools, flat_compare, banner, fluent):
        assert check_complexity(src) is None, tree_depth_estimate(src)
        assert index_source("f.py", src).error == ""
    import pathlib
    for p in pathlib.Path(__file__).resolve().parents[1].joinpath("nsoh").rglob("*.py"):
        assert tree_depth_estimate(p.read_text(encoding="utf-8"))[0] < MAX_TREE_DEPTH // 4, p


def test_complexity_guard_survives_malformed_source():
    from nsoh.utilities.pysafe import tree_depth_estimate
    for src in ("x = (" * 300, "'''unterminated\n" * 50, "def f(:\n" * 100, "x = 1\x00\n" * 50, "\t\n  x\n" * 100):
        tree_depth_estimate(src)          # must not raise
