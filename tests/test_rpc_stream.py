import io
import json


def _run_rpc(toy, monkeypatch, params):
    from nsoh.core.workspace import Workspace
    from nsoh.llm.client import ScriptedLLM
    from nsoh.rpc import RpcServer
    from nsoh.utilities.config import HarnessConfig
    from nsoh.utilities.telemetry import Telemetry

    monkeypatch.setattr(Workspace, "patch", lambda self: "")
    final = {"thought": "done", "action": {"tool": "final", "args": {"answer": "42"}}}
    llm = ScriptedLLM([final])
    request = {"id": 1, "method": "ask", "params": {"task": "what is add?", **params}}
    out = io.StringIO()
    RpcServer(HarnessConfig.load(toy), llm, Telemetry(), io.StringIO(json.dumps(request) + "\n"), out).serve()
    messages = [json.loads(line) for line in out.getvalue().splitlines()]
    return messages, next(m["result"] for m in messages if m.get("id") == 1)


def test_rpc_ask_returns_answer(toy, monkeypatch):
    messages, result = _run_rpc(toy, monkeypatch, {})
    assert result["answer"] == "42"
    assert result["ok"]
    assert result["stopped"] == "final"
    assert not [m for m in messages if m.get("event") == "answer"]


def test_rpc_stream_param_does_not_change_current_response(toy, monkeypatch):
    messages, result = _run_rpc(toy, monkeypatch, {"stream": True})
    assert result["answer"] == "42"
    assert not [m for m in messages if m.get("event") == "answer"]
