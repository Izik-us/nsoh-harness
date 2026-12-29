import io
import json

from nsoh.core.agent import AgentLoop
from nsoh.core.models import ModelManager
from nsoh.core.repl import Repl
from nsoh.core.workspace import Workspace
from nsoh.llm.client import ScriptedLLM
from nsoh.mcp_server import McpServer
from nsoh.memory.manager import MemoryManager
from nsoh.rpc import RpcServer
from nsoh.tools.builtin import default_registry
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions
from nsoh.utilities.telemetry import Telemetry

FIX = {"edits": [{"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a + b"}], "title": "fix add"}


def act(tool, args=None, thought="t", graph=None):
    return {"thought": thought, "graph": graph or [], "action": {"tool": tool, "args": args or {}}}


def agent(toy, script, rag=False):
    cfg = HarnessConfig.load(toy, require_read_before_edit=False)
    llm = ScriptedLLM(script)
    ws = Workspace(cfg, llm)
    mem = MemoryManager(cfg)
    events = []
    return AgentLoop(ws, llm, default_registry(), mem, cfg, on_event=lambda k, d: events.append(k), use_rag=rag), ws, mem, llm, events


def test_toolbook_context_block_losslessly_columnar(toy):
    ag, ws, _, _, _ = agent(toy, [])
    ag.book.stats["unrelated_history"] = {
        "calls": 17,
        "marker": "must remain unfiltered",
        "nullable": None,
    }
    block = ag.book.context_block()
    tools = json.loads(next(line.removeprefix("tools=") for line in block.splitlines() if line.startswith("tools=")))
    columns, rows = tools
    decoded = {
        tool: {
            column: value
            for i, (column, value) in enumerate(zip(columns, values))
            if i not in missing
        }
        for tool, values, missing in rows
    }

    assert decoded == ag.book.stats
    ws.close()


def test_full_history_views_are_capped_for_large_context_budgets(toy):
    ag, ws, *_ = agent(toy, [act("final", {"answer": "ok"})])
    assert ag._levels(0)[0] == (2, 14, 1400)
    assert ag._levels(100_000)[0] == (2, 14, 6000)
    ws.close()


def test_agent_reads_edits_verifies_finishes(toy):
    ag, ws, mem, llm, ev = agent(toy, [
        act("read_symbol", {"symbol": "pkg/core.py::add"}, graph=[{"op": "add", "kind": "hypothesis", "text": "add subtracts", "parent": "g1"}]),
        act("edit", FIX, graph=[{"op": "evidence", "id": "h1", "stance": "supports", "text": "source shows a - b", "source": 1}]),
        act("run_tests", {"paths": ["tests"]}),
        act("final", {"answer": "fixed add"})])
    ag.perms = Permissions(None, mode="auto")
    res = ag.run("why does total return the wrong value?")
    assert res.ok and res.final == "fixed add" and "return a + b" in res.patch and ws.commits == ["fix add"]
    assert ag.got.nodes["h1"].score > 0.65
    assert any(f.stale for f in mem.ledger.facts)                       # read_symbol fact invalidated by the edit
    assert any("edited pkg/core.py" in f.text and not f.stale for f in mem.ledger.facts)
    assert "return a - b" in (toy / "pkg/core.py").read_text()          # real repo untouched
    ws.close()


def test_failed_edit_is_rolled_back_and_explained(toy):
    bad = {"edits": [{"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a * b"}]}
    ag, ws, mem, llm, ev = agent(toy, [act("edit", bad), act("final", {"answer": "gave up"})])
    res = ag.run("fix add")
    assert res.steps[0].ok is False and "REJECTED" in res.steps[0].obs and "test_add" in res.steps[0].obs
    assert not ws.commits and res.patch == ""
    ws.close()


def test_loop_and_invalid_json_guards(toy):
    ag, ws, *_ = agent(toy, [act("search_code", {"query": "add"})])
    assert ag.run("x", max_steps=10).stopped == "loop"
    ws.close()
    ag, ws, *_ = agent(toy, ["garbage"])
    assert ag.run("x").stopped == "invalid-json"
    ws.close()


def test_agent_uses_configured_session_temperature(toy):
    ag, ws, _, llm, _ = agent(toy, [act("final", {"answer": "ok"})])
    ag.cfg.temperature = 0.73

    res = ag.run("answer briefly")

    assert res.ok and llm.calls[0]["temperature"] == 0.73
    ws.close()


def test_duplicate_read_points_to_gathered_result_and_recall(toy):
    ag, ws, _, llm, _ = agent(toy, [
        act("read_file", {"path": "pkg/core.py"}),
        act("read_file", {"path": "pkg/core.py"}),
        act("final", {"answer": "The file was already read; I used the stored result."}),
    ])
    res = ag.run("summarize the relevant source")
    repeated = llm.calls[2]["messages"][1]["content"]
    assert res.ok and res.stopped == "final"
    assert "GATHERED EVIDENCE INDEX" in repeated and "pkg/core.py" in repeated
    assert "recall_step(n=1)" in repeated and "DUPLICATE RECOVERY" in repeated
    assert "DUPLICATE REQUEST" in res.steps[1].obs
    assert "replaying its cached result" in res.steps[1].obs
    assert "return a - b" in res.steps[1].obs
    assert res.steps[1].cached == 1
    ws.close()


def test_duplicate_recall_replays_full_original_observation(toy):
    ag, ws, _, llm, _ = agent(toy, [
        act("read_file", {"path": "pkg/core.py"}),
        act("recall_step", {"n": 1}),
        act("recall_step", {"n": 1}),
        act("final", {"answer": "I used the cached source result."}),
    ])
    res = ag.run("inspect the source and use the stored result")
    assert res.ok and res.stopped == "final"
    assert res.steps[2].cached == 2
    assert "DUPLICATE REQUEST" in res.steps[2].obs
    assert "replaying its cached result" in res.steps[2].obs
    assert "return a - b" in res.steps[2].obs
    assert "DUPLICATE RECOVERY" in llm.calls[3]["messages"][1]["content"]
    ws.close()


def test_prompt_keeps_complete_books_task_and_nested_recall_history(toy):
    task = "Check λ exactly.\nKeep this second line and its trailing spaces.  "
    ag, ws, _, llm, _ = agent(toy, [
        act("read_file", {"path": "pkg/core.py"}),
        act("recall_step", {"n": 1}),
        act("recall_step", {"n": 2}),
        act("recall_step", {"n": 3}),
        act("final", {"answer": "The original read and recall chain are available."}),
    ])
    ag.book.stats["unrelated_history"] = {"calls": 17, "marker": "must remain unfiltered"}
    expected_symbols = ws.book.context_block()

    res = ag.run(task)

    assert res.ok and res.stopped == "final"
    assert len(llm.calls) == 5
    for call in llm.calls:
        prompt = call["messages"][1]["content"]
        assert f"# TASK\n{task}" in prompt
        assert expected_symbols in prompt
        assert "# TOOLBOOK (complete learned tool data" in prompt
        assert '"unrelated_history"' in prompt
        assert '"must remain unfiltered"' in prompt
    final_prompt = llm.calls[4]["messages"][1]["content"]
    for record in (
        'step 1: read_file({"path": "pkg/core.py"}) ok',
        'step 2: recall_step({"n": 1}) ok',
        'step 3: recall_step({"n": 2}) ok',
        'step 4: recall_step({"n": 3}) ok',
    ):
        assert record in final_prompt
    assert "return a - b" in final_prompt
    assert "complete active turn" in final_prompt
    ws.close()


def test_rag_plan_runs_first(toy):
    ag, ws, mem, llm, ev = agent(toy, [{"queries": ["add"], "symbols": ["Calculator.total"]}, act("final", {"answer": "ok"})], rag=True)
    assert ag.run("explain total").ok and "plan" in ev and ev.index("plan") < ev.index("thinking")
    assert "RETRIEVED CARDS" in llm.calls[1]["messages"][1]["content"]
    ws.close()


def test_mcp_server(toy):
    cfg = HarnessConfig.load(toy)
    reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_code", "arguments": {"query": "mean of list"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "edit", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "nope"}]
    out = io.StringIO()
    srv = McpServer(cfg, None, io.StringIO("\n".join(map(json.dumps, reqs)) + "\n"), out)
    srv.serve()
    r = {m["id"]: m for m in map(json.loads, out.getvalue().strip().split("\n"))}
    assert r[1]["result"]["protocolVersion"] == "2025-06-18" and len(r) == 5            # notification gets no reply
    names = {t["name"] for t in r[2]["result"]["tools"]}
    assert "search_code" in names and "edit" not in names and "nsoh_ask" not in names
    assert "Calculator.mean" in r[3]["result"]["content"][0]["text"] and not r[3]["result"]["isError"]
    assert r[4]["result"]["isError"] and r[5]["error"]["code"] == -32601
    assert "nsoh_ask" in {t["name"] for t in McpServer(cfg, ScriptedLLM([{}])).tool_list()}
    srv.ws.close()


def test_rpc_server(toy):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{"queries": ["x"]}, act("search_code", {"query": "add"}), act("final", {"answer": "42"})])
    reqs = [{"id": 1, "method": "status"}, {"id": 2, "method": "find", "params": {"query": "mean"}},
            {"id": 3, "method": "ask", "params": {"task": "what is add?", "editor": {"file": "pkg/core.py", "diagnostics": [{"line": 3, "message": "x"}]}}},
            {"id": 4, "method": "bogus"}, {"id": 5, "method": "shutdown"}]
    out = io.StringIO()
    RpcServer(cfg, llm, Telemetry(), io.StringIO("\n".join(map(json.dumps, reqs)) + "\n"), out).serve()
    msgs = [json.loads(l) for l in out.getvalue().strip().split("\n")]
    res = {m["id"]: m for m in msgs if "id" in m}
    assert res[1]["result"]["symbols"] > 5 and "Calculator.mean" in res[2]["result"]["output"]
    assert res[3]["result"]["answer"] == "42" and res[3]["result"]["steps"] == 1
    assert "unknown method" in res[4]["error"]["message"] and any(m.get("event") == "step" for m in msgs)
    assert "pkg/core.py" in llm.calls[1]["messages"][1]["content"]             # editor context reached the prompt


def test_rpc_connect_selects_model(monkeypatch, toy):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([])
    models = [{"name": "alpha:1b", "size": 2_000_000_000}, {"name": "beta:2b", "size": 4_000_000_000}]
    monkeypatch.setattr(ModelManager, "list_models", lambda self: (models, ""))
    monkeypatch.setattr(ModelManager, "has", lambda self, name: any(m["name"] == name for m in models))
    monkeypatch.setattr(
        ModelManager,
        "ensure",
        lambda self, name, num_ctx=8192, **kw: {"ready": True, "load_s": 0.5, "num_ctx": min(num_ctx, 8192), "warnings": []},
    )
    reqs = [
        {"id": 1, "method": "connect_info"},
        {"id": 2, "method": "connect", "params": {"url": "http://localhost:11434", "model": "beta:2b"}},
        {"id": 3, "method": "connect", "params": {"model": "nope:1b"}},
        {"id": 4, "method": "shutdown"},
    ]
    out = io.StringIO()
    RpcServer(cfg, llm, Telemetry(), io.StringIO("\n".join(map(json.dumps, reqs)) + "\n"), out).serve()
    res = {m["id"]: m for m in map(json.loads, out.getvalue().strip().split("\n")) if "id" in m}
    assert [m["name"] for m in res[1]["result"]["models"]] == ["alpha:1b", "beta:2b"]
    assert res[2]["result"]["ok"] and res[2]["result"]["model"] == "beta:2b"
    assert cfg.model == llm.model == "beta:2b" and cfg.num_ctx == 8192
    assert "not installed" in res[3]["error"]["message"]


def test_rpc_status_and_mcp_detection(monkeypatch, toy):
    from nsoh.utilities import mcp_detect

    found = {"servers": [{"name": "nsoh", "nsoh": True}], "checked": ["x"], "errors": []}
    monkeypatch.setattr(mcp_detect, "detect_mcp_servers", lambda repo, home=None: found)
    cfg = HarnessConfig.load(toy)
    reqs = [
        {"id": 1, "method": "status"},
        {"id": 2, "method": "mcp_servers"},
        {"id": 3, "method": "shutdown"},
    ]
    out = io.StringIO()
    RpcServer(cfg, ScriptedLLM([]), Telemetry(), io.StringIO("\n".join(map(json.dumps, reqs)) + "\n"), out).serve()
    res = {m["id"]: m for m in map(json.loads, out.getvalue().strip().split("\n")) if "id" in m}
    assert res[1]["result"]["mcp"] == {"count": 1, "nsoh": True}
    assert res[2]["result"]["servers"] == found["servers"]


def test_repl_session(toy):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{"queries": ["add"]}, act("read_symbol", {"symbol": "pkg/core.py::add"}), act("final", {"answer": "add subtracts"})])
    lines = iter(["/find mean", "/tools", "what does add do?", "/facts", "/memory", "/ctx", "/status", "/set pack_budget 3000", "/bogus", "/quit"])
    out = io.StringIO()
    Repl(cfg, llm, Telemetry(), out, lambda prompt="": next(lines), color=False).start(warm=False)
    text = out.getvalue()
    for needle in ["NSOH 0.4", "Calculator.mean", "read_symbol(", "add subtracts", "pack_budget = 3000",
                   "unknown command /bogus", "no model calls yet", "calls"]:
        assert needle in text, needle
    assert "working_facts" in text
