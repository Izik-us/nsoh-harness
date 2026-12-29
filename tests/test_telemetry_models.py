import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError

import pytest

from nsoh.core.models import ModelManager
from nsoh.llm.client import OllamaLLM
from nsoh.utilities.telemetry import CallStats, Telemetry, context_window, model_state

STATS = {"prompt_eval_count": 1000, "eval_count": 200, "load_duration": int(5e8), "prompt_eval_duration": int(1e9),
         "eval_duration": int(4e9), "total_duration": int(5.5e9)}
CONTENT = json.dumps({"thought": "t", "action": {"tool": "final", "args": {"answer": "hi"}}})
INSTALLED = {"gemma4:12b"}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.path == "/api/tags":
            self._send({"models": [{"name": n, "size": 9e9} for n in INSTALLED]})
        elif self.path == "/api/ps":
            self._send({"models": [{"name": "gemma4:12b", "size": 9e9, "size_vram": 9e9, "context_length": 8192}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/chat" and body.get("stream"):
            self.send_response(200); self.end_headers()
            if body.get("model") == "thinking:9b":
                self.wfile.write((json.dumps({"message": {"content": "", "thinking": "reasoning"}, "done": False}) + "\n").encode())
                self.wfile.write((json.dumps({"message": {"content": ""}, "done": True, "done_reason": "stop"}) + "\n").encode())
                return
            for i in range(0, len(CONTENT), 10):
                self.wfile.write((json.dumps({"message": {"content": CONTENT[i:i + 10]}, "done": False}) + "\n").encode())
            self.wfile.write((json.dumps({"message": {"content": ""}, "done": True, **STATS}) + "\n").encode())
        elif self.path == "/api/chat":
            self._send({"message": {"content": CONTENT}, "done": True, **STATS})
        elif self.path == "/api/show":
            self._send({"details": {"family": "gemma", "parameter_size": "12B", "quantization_level": "Q4_K_M"},
                        "model_info": {"gemma.context_length": 131072}, "capabilities": ["completion"]})
        elif self.path == "/api/generate":
            self._send({"done": True})
        elif self.path == "/api/pull":
            self.send_response(200); self.end_headers()
            for ev in ({"status": "pulling", "total": 100, "completed": 50}, {"status": "success"}):
                self.wfile.write((json.dumps(ev) + "\n").encode())
            INSTALLED.add(body["model"])


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


SCHEMA = {"type": "object", "required": ["thought", "action"], "properties": {"thought": {"type": "string"}, "action": {"type": "object"}}}


def test_stats_and_statusline(server):
    tel = Telemetry()
    r = OllamaLLM("gemma4:12b", server, 8192, telemetry=tel).chat([{"role": "user", "content": "x"}], schema=SCHEMA)
    s = r.stats
    assert r.ok and s.purpose == "agent"
    assert s.gen_tps == pytest.approx(50) and s.prompt_tps == pytest.approx(1000) and s.ttft == pytest.approx(1.5)
    assert s.ctx_pct == pytest.approx(1200 / 8192 * 100)
    line = tel.statusline(model_state(server, "gemma4:12b"), color=False)
    assert "50.0 tok/s" in line and "last ctx 15%" in line and "100%GPU" in line and "gemma4:12b" in line
    active_window = tel.statusline({"loaded": True, "name": "gemma4:12b", "context_length": 4096}, color=False)
    assert "last ctx 29%" in active_window and "(1.2k/4.1k)" in active_window
    assert "avg 50.0 tok/s" in tel.render()


def test_streaming_tokens(server):
    got = []
    r = OllamaLLM("gemma4:12b", server, 8192).chat([{"role": "user", "content": "x"}], schema=SCHEMA, on_token=got.append)
    assert "".join(got) == CONTENT and r.ok and r.stats.gen_tokens == 200 and len(got) > 3


def test_streaming_thinking_is_received_without_becoming_final_content(server):
    llm = OllamaLLM("thinking:9b", server, 8192)
    got = []
    r = llm.chat([{"role": "user", "content": "x"}], schema=SCHEMA, on_token=got.append)
    assert not r.ok and r.kind == "parse"
    assert r.text == "" and "".join(got) == "reasoning"
    assert r.response_meta["thinking"] == "reasoning"


def test_chat_rejects_malformed_server_payloads():
    llm = OllamaLLM("model")
    llm._post = lambda *args, **kwargs: []
    r = llm.chat([{"role": "user", "content": "x"}])
    assert not r.ok and "JSON object" in r.error
    llm._post = lambda *args, **kwargs: {"message": {"content": 1}}
    r = llm.chat([{"role": "user", "content": "x"}])
    assert not r.ok and "message.content" in r.error


def test_context_percentage_uses_loaded_window_for_matching_model():
    call = CallStats(model="gemma4:12b", prompt_tokens=1000, gen_tokens=200, num_ctx=8192)
    window, source = context_window(call, {"loaded": True, "name": "gemma4:12b", "context_length": 4096})
    assert (window, source) == (4096, "Ollama loaded window")
    assert call.ctx_pct_for(window) == pytest.approx(1200 / 4096 * 100)
    assert context_window(call, {"loaded": True, "name": "other:7b", "context_length": 4096}) == (8192, "configured window")


def test_model_manager(server):
    mm = ModelManager(server)
    assert mm.has("gemma4:12b") and not mm.has("other:7b")
    ok = mm.ensure("gemma4:12b", num_ctx=200000)
    assert ok["ready"] and ok["max_ctx"] == 131072 and ok["params"] == "12B"
    assert any("exceeds" in w for w in ok["warnings"])
    miss = mm.ensure("other:7b")
    assert not miss["ready"] and "not installed" in miss["error"]
    pulled = mm.ensure("other:7b", auto_pull=True)
    assert pulled["ready"]
    assert not ModelManager("http://127.0.0.1:9").ensure("x")["ready"]


def test_model_load_preserves_ollama_http_error_body():
    mm = ModelManager()

    def fail(*args, **kwargs):
        raise HTTPError("http://localhost:11434/api/generate", 500, "Internal Server Error", {},
                        io.BytesIO(b'{"error":"model requires more system memory"}'))

    mm._post = fail
    result = mm.load("qwen3.5:9b", num_ctx=262100)
    assert not result["ok"]
    assert result["error"] == "Ollama HTTP 500: model requires more system memory"


def test_model_load_rejects_incomplete_response():
    mm = ModelManager()
    mm._post = lambda *args, **kwargs: {"done": False}
    result = mm.load("qwen3.5:9b", num_ctx=262100)
    assert not result["ok"]
    assert result["error"] == "Ollama load response did not complete"


def test_model_show_prefers_authoritative_parameter_count():
    mm = ModelManager()
    mm._post = lambda *args, **kwargs: {
        "details": {"family": "qwen35", "parameter_size": "1.28M", "quantization_level": "Q4_K_M"},
        "model_info": {"general.size_label": "9.0B", "general.parameter_count": 9197093888,
                       "qwen35.context_length": 262144},
    }
    result = mm.show("qwopus-coder-9b:latest")
    assert result["params"] == "9.0B"
    assert result["max_ctx"] == 262144


def test_model_manager_retries_memory_limited_context_only():
    class MM(ModelManager):
        attempts = []

        def reachable(self):
            return True

        def has(self, name):
            return True

        def show(self, name):
            return {"max_ctx": 262144}

        def load(self, name, num_ctx=8192, keep_alive="60m"):
            self.attempts.append(num_ctx)
            if num_ctx > 32768:
                return {"ok": False, "error": "Ollama HTTP 500: model requires more system memory", "load_s": 0.1}
            return {"ok": True, "load_s": 0.2}

    mm = MM()
    result = mm.ensure("qwen3.5:9b", num_ctx=262100)
    assert result["ready"]
    assert result["num_ctx"] == 32762
    assert mm.attempts == [262100, 131050, 65525, 32762]
    assert any("loaded with num_ctx 32762" in warning for warning in result["warnings"])


def test_model_manager_does_not_retry_non_memory_load_errors():
    class MM(ModelManager):
        attempts = 0

        def reachable(self):
            return True

        def has(self, name):
            return True

        def show(self, name):
            return {}

        def load(self, name, num_ctx=8192, keep_alive="60m"):
            self.attempts += 1
            return {"ok": False, "error": "Ollama HTTP 500: invalid model format", "load_s": 0.1}

    mm = MM()
    result = mm.ensure("qwen3.5:9b", num_ctx=262100)
    assert not result["ready"]
    assert result["error"] == "Ollama HTTP 500: invalid model format"
    assert mm.attempts == 1


def test_stream_without_done_is_rejected_and_keeps_diagnostics():
    llm = OllamaLLM("model")
    llm._post = lambda *args, **kwargs: {
        "message": {"content": '{"thought":"partial"'},
        "_stream_complete": False,
        "done": None,
        "eval_count": 17,
    }
    r = llm.chat([{"role": "user", "content": "x"}], schema=SCHEMA, temperature=0.2, on_token=lambda _: None)
    assert not r.ok
    assert "incomplete generation" in r.error
    assert r.text == '{"thought":"partial"'
    assert r.response_meta["stream_complete"] is False
    assert r.response_meta["eval_count"] == 17


def test_schema_failure_is_distinguished_from_json_extraction_failure():
    llm = OllamaLLM("model")
    llm._post = lambda *args, **kwargs: {"message": {"content": '{"thought":"missing action"}'}, "done": True}
    r = llm.chat([{"role": "user", "content": "x"}], schema=SCHEMA)
    assert not r.ok
    assert "schema validation failed" in r.error
    assert "$.action: missing" in r.error
    assert r.response_meta["done"] is True
