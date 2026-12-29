import io
import json

import pytest

from nsoh.stream import AnswerStream

ANSWER = 'Line one\n"quoted" \\ back — é 🚀 end'


def reply(tool="final", ascii_only=True):
    return json.dumps({"thought": 'see "action": {"answer": "no"}',
                       "graph": [{"answer": "not this"}],
                       "action": {"tool": tool, "args": {"answer": ANSWER}}}, ensure_ascii=ascii_only)


@pytest.mark.parametrize("size", [1, 2, 3, 7, 10_000])
@pytest.mark.parametrize("ascii_only", [True, False])
def test_answer_survives_any_chunking(size, ascii_only):
    text, stream = reply(ascii_only=ascii_only), AnswerStream()
    got = "".join(stream.feed(text[i:i + size]) for i in range(0, len(text), size))
    assert got == ANSWER


def test_only_final_answers_are_streamed():
    assert AnswerStream().feed(reply("read_file")) == ""


def test_reset_forgets_a_truncated_reply():
    stream = AnswerStream()
    stream.feed(reply()[:-20])
    stream.reset()
    assert stream.feed("```json\n" + reply()) == ANSWER


def _run_rpc(toy, monkeypatch, params, before=lambda: None):
    from nsoh.config import HarnessConfig
    from nsoh.llm.client import ScriptedLLM
    from nsoh.rpc import RpcServer
    from nsoh.telemetry import Telemetry
    from nsoh.workspace import Workspace

    monkeypatch.setattr(Workspace, "patch", lambda self: "")
    final = {"thought": "done", "action": {"tool": "final", "args": {"answer": "42"}}}
    llm = ScriptedLLM([{"queries": ["x"]}, final])
    before()
    request = {"id": 1, "method": "ask", "params": {"task": "what is add?", **params}}
    out = io.StringIO()
    RpcServer(HarnessConfig.load(toy), llm, Telemetry(), io.StringIO(json.dumps(request) + "\n"), out).serve()
    messages = [json.loads(line) for line in out.getvalue().splitlines()]
    return messages, next(m["result"] for m in messages if m.get("id") == 1), llm


def test_rpc_streams_only_when_asked(toy, monkeypatch):
    messages, result, _ = _run_rpc(toy, monkeypatch, {})
    assert result["answer"] == "42"
    assert not [m for m in messages if str(m.get("event", "")).startswith("answer")]
    messages, result, llm = _run_rpc(toy, monkeypatch, {"stream": True, "editor": {"line": 3, "line_text": "return a - b"}})
    assert "".join(m["data"]["text"] for m in messages if m.get("event") == "answer") == result["answer"] == "42"
    assert "cursor on line 3: return a - b" in llm.calls[-1]["messages"][1]["content"]


def test_rpc_cancel_file_stops_the_request(toy, tmp_path, monkeypatch):
    flag = tmp_path / "cancel"
    _, result, _ = _run_rpc(toy, monkeypatch, {"cancel_file": str(flag)}, before=flag.touch)
    assert result["stopped"] == "interrupted" and not result["ok"]
