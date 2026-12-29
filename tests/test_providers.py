import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from nsoh.llm import providers
from nsoh.llm.client import AnthropicLLM, OllamaLLM, OpenAICompatLLM
from nsoh.rpc import RpcServer
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.telemetry import Telemetry


class ProviderHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path == "/v1/models":
            if self.headers.get("Authorization") != "Bearer secret":
                return self._json({"error": {"message": "bad key"}}, 401)
            return self._json({"data": [{"id": "model-b"}, {"id": "model-a", "size": 123}]})
        if self.path == "/anthropic/v1/models":
            if self.headers.get("x-api-key") != "claude-key":
                return self._json({"error": {"message": "bad key"}}, 401)
            return self._json({"data": [{"id": "claude-a", "display_name": "Claude A"}]})
        if self.path == "/no-models/v1/models":
            return self._json({"error": {"message": "not found"}}, 404)
        self._json({"error": {"message": "not found"}}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/chat/completions":
            if self.headers.get("Authorization") != "Bearer secret":
                return self._json({"error": {"message": "bad key"}}, 401)
            if "response_format" in body and body.get("model") == "no-json-format":
                return self._json({"error": {"message": "response_format unsupported"}}, 400)
            content = json.dumps({"thought": "t", "action": {"tool": "final", "args": {"answer": "hi"}}})
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for i in range(0, len(content), 12):
                    chunk = {"choices": [{"delta": {"content": content[i:i + 12]}, "finish_reason": None}]}
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                final = {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 11, "completion_tokens": 7}}
                self.wfile.write(("data: " + json.dumps(final) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            return self._json({
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            })
        if self.path == "/anthropic/v1/messages":
            if self.headers.get("x-api-key") != "claude-key" or self.headers.get("anthropic-version") != "2023-06-01":
                return self._json({"error": {"message": "bad headers"}}, 401)
            assert body.get("system") == "be brief"
            return self._json({
                "content": [{"type": "text", "text": "hello"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 4, "output_tokens": 2},
            })
        self._json({"error": {"message": "not found"}}, 404)


@pytest.fixture
def provider_server():
    srv = HTTPServer(("127.0.0.1", 0), ProviderHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


SCHEMA = {"type": "object", "required": ["thought", "action"],
          "properties": {"thought": {"type": "string"}, "action": {"type": "object"}}}


def test_provider_registry_has_30_plus_and_links():
    specs = providers.provider_specs()
    assert len(specs) >= 30
    ids = {p["id"] for p in specs}
    for wanted in (
        "ollama", "lmstudio", "vllm", "llama-cpp", "openai", "openrouter", "anthropic", "gemini", "groq",
        "deepseek", "mistral", "together", "xai", "cohere", "fireworks", "perplexity", "deepinfra",
        "cerebras", "sambanova", "nvidia", "huggingface", "github", "dashscope", "moonshot", "zhipu",
        "minimax", "siliconflow", "novita", "nebius", "hyperbolic", "custom",
    ):
        assert wanted in ids
    by_id = {p["id"]: p for p in specs}
    assert by_id["openai"]["url"].startswith("https://api.openai.com/")
    assert by_id["openai"]["link"].startswith("https://platform.openai.com/")
    assert by_id["openai"]["key_env"] == "OPENAI_API_KEY"
    assert by_id["openai"]["requires_key"] is True
    assert by_id["ollama"]["local"] is True and by_id["ollama"]["key_env"] == ""
    assert by_id["custom"]["kind"] == "openai"


def test_provider_detection_inference_and_env():
    assert providers.infer_provider("https://openrouter.ai/api/v1") == "openrouter"
    assert providers.infer_provider("http://localhost:11434") == "ollama"
    assert providers.infer_provider("http://localhost:8000/v1") == "vllm"
    assert providers.infer_provider("http://localhost:1234/v1") == "lmstudio"
    assert providers.infer_provider("https://api.groq.com/openai/v1") == "groq"
    assert providers.infer_provider("https://unknown.example.com/v1") == "custom"
    assert providers.normalize_provider_id("claude") == "anthropic"
    assert providers.normalize_provider_id("google") == "gemini"
    assert providers.normalize_provider_id("llama.cpp") == "llama-cpp"
    assert providers.get_provider("google")["id"] == "gemini"
    assert providers.get_provider("nope") is None

    env = {"OPENAI_API_KEY": "sk-test", "GEMINI_API_KEY": "gk-test"}
    detected = providers.detect_env_providers(env)
    assert "openai" in detected and "gemini" in detected and "anthropic" not in detected
    specs = {p["id"]: p for p in providers.provider_specs(env=env)}
    assert specs["openai"]["detected"] is True and specs["openai"]["key_set"] is True
    assert specs["openai"]["detected_reason"].startswith("key set")
    assert specs["anthropic"]["detected"] is False and specs["anthropic"]["key_set"] is False
    probe = providers.detect_provider("https://api.deepseek.com/v1", env=env)
    assert probe["provider"] == "deepseek" and probe["name"] == "DeepSeek"


def test_model_detection_live_and_fallback(provider_server, monkeypatch):
    # Live listing.
    models, err = providers.list_models("openai", provider_server + "/v1", "secret")
    assert not err and [m["name"] for m in models] == ["model-a", "model-b"]
    dm = providers.detect_models("openai", provider_server + "/v1", "secret")
    assert dm["source"] == "api" and [m["name"] for m in dm["models"]] == ["model-a", "model-b"]

    # Fallback to known models when live listing fails for non-auth reason.
    dm2 = providers.detect_models("openai", provider_server + "/no-models/v1", "secret")
    assert dm2["source"] == "known"
    assert any(m["name"] == "gpt-4o-mini" for m in dm2["models"])

    # Auth failure should NOT fall back to known models.
    dm3 = providers.detect_models("openai", provider_server + "/v1", "wrong")
    assert dm3["source"] == "none"
    assert dm3["models"] == []
    assert "bad key" in dm3["error"].lower() or "401" in dm3["error"]


def test_openai_compat_client_chat_stream_retry(provider_server):
    llm = OpenAICompatLLM("model-a", provider_server + "/v1", "secret", 4096)
    res = llm.chat([{"role": "user", "content": "x"}], schema=SCHEMA)
    assert res.ok and res.data["action"]["tool"] == "final"
    got = []
    streamed = llm.chat([{"role": "user", "content": "x"}], schema=SCHEMA, on_token=got.append)
    assert streamed.ok and "".join(got) == streamed.text
    retry = OpenAICompatLLM("no-json-format", provider_server + "/v1", "secret")
    assert retry.chat([{"role": "user", "content": "x"}], schema=SCHEMA).ok


def test_anthropic_client(provider_server):
    models, err = providers.list_models("anthropic", provider_server + "/anthropic/v1", "claude-key")
    assert not err and [m["name"] for m in models] == ["claude-a"]
    llm = AnthropicLLM("claude-a", provider_server + "/anthropic/v1", "claude-key")
    res = llm.chat([{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}])
    assert res.ok and res.text == "hello" and res.stats.prompt_tokens == 4 and res.stats.gen_tokens == 2


def test_rpc_connect_switches_provider_and_workspace(toy, provider_server, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = HarnessConfig.load(toy)
    llm = OllamaLLM(cfg.model, cfg.ollama_url, cfg.num_ctx)
    reqs = [
        {"id": 1, "method": "status"},
        {"id": 2, "method": "providers"},
        {"id": 3, "method": "detect_providers", "params": {"url": "https://api.openai.com/v1"}},
        {"id": 4, "method": "connect_info", "params": {"provider": "openai", "url": provider_server + "/v1", "api_key": "secret"}},
        {"id": 5, "method": "connect", "params": {"provider": "openai", "url": provider_server + "/v1", "model": "model-a", "api_key": "secret"}},
        {"id": 6, "method": "status"},
        {"id": 7, "method": "shutdown"},
    ]
    out = io.StringIO()
    server = RpcServer(cfg, llm, Telemetry(), io.StringIO("\n".join(map(json.dumps, reqs)) + "\n"), out)
    server.serve()
    res = {m["id"]: m for m in map(json.loads, out.getvalue().strip().split("\n")) if "id" in m}
    assert len(res[2]["result"]["providers"]) >= 30
    assert res[3]["result"]["inferred"]["provider"] == "openai"
    info = res[4]["result"]
    assert info["provider"] == "openai" and info["error"] == ""
    assert [m["name"] for m in info["models"]] == ["model-a", "model-b"]
    assert info["model_source"] == "api"
    assert res[5]["result"]["ok"] and res[5]["result"]["provider"] == "openai"
    assert cfg.model == "model-a"
    assert isinstance(server.llm, OpenAICompatLLM)
    assert server.llm.provider == "openai" and server.llm.api_key == "secret"
    st = res[6]["result"]
    assert st["provider"] == "openai" and st["provider_name"] == "OpenAI"
    assert st["model"] == "model-a" and st["url"] == provider_server + "/v1"


def test_rpc_connect_hosted_requires_api_key(toy, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = HarnessConfig.load(toy)
    reqs = [
        {"id": 1, "method": "connect", "params": {"provider": "openai", "url": "https://api.openai.com/v1", "model": "gpt-4o-mini"}},
        {"id": 2, "method": "shutdown"},
    ]
    out = io.StringIO()
    RpcServer(cfg, OllamaLLM(cfg.model, cfg.ollama_url, cfg.num_ctx), Telemetry(),
              io.StringIO("\n".join(map(json.dumps, reqs)) + "\n"), out).serve()
    res = {m["id"]: m for m in map(json.loads, out.getvalue().strip().split("\n")) if "id" in m}
    assert "needs an API key" in res[1]["error"]["message"]
