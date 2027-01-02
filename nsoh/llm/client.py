from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class LLMResult:
    text: str = ""
    data: Any = None
    ok: bool = True
    error: str = ""
    mean_logprob: float | None = None
    stats: Any = None
    response_meta: dict = field(default_factory=dict)
    # failure kind: "" (none), "transport" (no usable response), "http" (server replied with an error status),
    # "server" (error reported inside the response/stream), "truncated" (stopped at the reply limit),
    # "parse" (no JSON object), "schema" (JSON that does not match the schema; see schema_errors)
    kind: str = ""
    http_status: int | None = None
    schema_errors: list = field(default_factory=list)


class LLM(Protocol):
    def chat(self, messages: list[dict], schema: dict | None = None, temperature: float = 0.2,
             seed: int | None = None, max_tokens: int = 2048, purpose: str = "", on_token=None) -> LLMResult: ...
    def embed(self, texts: list[str]) -> list[list[float]] | None: ...


def validate(obj: Any, schema: dict, path: str = "$") -> list[str]:
    """Small JSON-schema validator for the subset used by tool and graph schemas."""
    errs: list[str] = []
    if "anyOf" in schema:
        choices = [validate(obj, candidate, path) for candidate in schema["anyOf"]]
        if not any(not errors for errors in choices):
            # A tool-call union: report the errors of the variant whose tool name matched, not a generic message.
            tool = obj.get("tool") if isinstance(obj, dict) else None
            named = [errors for candidate, errors in zip(schema["anyOf"], choices)
                     if tool is not None and tool in (((candidate.get("properties") or {}).get("tool") or {}).get("enum") or [])]
            if len(named) == 1:
                return named[0]
            return [f"{path}: does not match any allowed shape"]
    if "oneOf" in schema:
        choices = [validate(obj, candidate, path) for candidate in schema["oneOf"]]
        matches = sum(not errors for errors in choices)
        if matches != 1:
            return [f"{path}: must match exactly one allowed shape (matched {matches})"]
    if "enum" in schema and obj not in schema["enum"]:
        return [f"{path}: {str(obj)[:60]!r} not in allowed values"]
    t = schema.get("type")
    if t == "object":
        if not isinstance(obj, dict):
            return [f"{path}: expected object"]
        for k in schema.get("required", []):
            if k not in obj:
                errs.append(f"{path}.{k}: missing")
        allowed = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            errs.extend(f"{path}.{k}: additional property not allowed" for k in obj if k not in allowed)
        for k, sub in allowed.items():
            if k in obj:
                errs += validate(obj[k], sub, f"{path}.{k}")
    elif t == "array":
        if not isinstance(obj, list):
            return [f"{path}: expected array"]
        if len(obj) > schema.get("maxItems", 10**9):
            errs.append(f"{path}: too many items")
        if len(obj) < schema.get("minItems", 0):
            errs.append(f"{path}: too few items")
        for i, it in enumerate(obj):
            errs += validate(it, schema.get("items", {}), f"{path}[{i}]")
    elif t == "string" and not isinstance(obj, str):
        errs.append(f"{path}: expected string")
    elif t == "integer" and (isinstance(obj, bool) or not isinstance(obj, int)):
        errs.append(f"{path}: expected integer")
    elif t == "number" and (isinstance(obj, bool) or not isinstance(obj, (int, float))):
        errs.append(f"{path}: expected number")
    elif t == "boolean" and not isinstance(obj, bool):
        errs.append(f"{path}: expected boolean")
    return errs


def extract_json(text: str) -> Any:
    """Parse one complete JSON value, or one outer JSON object surrounded by prose/fences.

    Only the first object boundary is considered. This deliberately refuses to salvage a
    nested argument/example object from a malformed outer agent response.
    """
    if not isinstance(text, str):
        raise ValueError("response text must be a string")
    t = text.strip()
    if not t:
        raise ValueError("empty model response")
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", t, flags=re.IGNORECASE | re.DOTALL)
    if fenced:
        t = fenced.group(1).strip()
    try:
        parsed = json.loads(t)
        if not isinstance(parsed, dict):
            raise ValueError("agent response must be a JSON object")
        return parsed
    except json.JSONDecodeError as whole_error:
        start = t.find("{")
        if start < 0:
            raise ValueError("response contains no JSON object (plain text or empty output)") from whole_error
        try:
            value, end = json.JSONDecoder().raw_decode(t, start)
        except json.JSONDecodeError as exc:
            if exc.pos >= len(t) - 1 or "Unterminated" in exc.msg or "Expecting value" in exc.msg:
                reason = "truncated or malformed JSON object"
            else:
                reason = f"malformed JSON object: {exc.msg} at character {exc.pos}"
            raise ValueError(reason) from exc
        if not isinstance(value, dict):
            raise ValueError("agent response must be a JSON object")
        return value


def _purpose(schema: dict | None) -> str:
    req = set((schema or {}).get("required", []))
    return ("propose" if "edits" in req else "localize" if "targets" in req else "plan" if "subtasks" in req
            else "agent" if "action" in req else "plan" if "queries" in (schema or {}).get("properties", {}) else "chat")


class OllamaLLM:
    """Minimal Ollama client (stdlib only): schema-constrained decoding, streaming, telemetry."""

    def __init__(self, model: str, url: str = "http://localhost:11434", num_ctx: int = 8192,
                 embed_model: str = "nomic-embed-text", timeout: int = 9000, telemetry=None, keep_alive: str = "60m"):
        self.model, self.url, self.num_ctx = model, url.rstrip("/"), num_ctx
        self.embed_model, self.timeout, self.telemetry = embed_model, timeout, telemetry
        self.keep_alive = keep_alive
        self.window_cap: int | None = None      # model maximum / loaded context length, when known
        self._window_probed = False

    def _get_json(self, path: str, payload: dict | None = None, timeout: float = 3.0) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.url + path, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read())
        return d if isinstance(d, dict) else {}

    def window(self) -> int:
        """The window actually usable: the configured one, clamped to the model's maximum and the loaded context."""
        if not self._window_probed:
            self._window_probed = True
            caps = []
            try:
                info = self._get_json("/api/show", {"model": self.model}).get("model_info") or {}
                caps += [v for k, v in info.items() if str(k).endswith(".context_length")]
            except Exception:
                pass
            try:
                for m in self._get_json("/api/ps").get("models", []) or []:
                    if m.get("name") == self.model or m.get("model") == self.model:
                        caps.append(m.get("context_length"))
            except Exception:
                pass
            caps = [c for c in caps if isinstance(c, int) and not isinstance(c, bool) and c > 0]
            if caps:
                self.window_cap = min(caps + ([self.window_cap] if self.window_cap else []))
        return min(self.num_ctx, self.window_cap) if self.window_cap else self.num_ctx

    def _post(self, path: str, payload: dict, on_token=None) -> dict:
        req = urllib.request.Request(self.url + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            if not on_token:
                return json.loads(r.read())
            text, thinking, final = [], [], {}
            complete = False
            stream_error = ""
            try:
                for line in r:
                    if not line.strip():
                        continue
                    d = json.loads(line)
                    if isinstance(d, dict) and d.get("error"):
                        # The server reported a failure inside the stream: surface its message.
                        stream_error = f"server error: {d['error']}"
                        final = {"_server_error": str(d["error"])}
                        break
                    piece = d.get("message", {}).get("content", "")
                    if piece:
                        text.append(piece)
                        on_token(piece)
                    thought = d.get("message", {}).get("thinking", "")
                    if thought:
                        thinking.append(thought)
                        on_token(thought)
                    if d.get("done") is True:
                        final, complete = d, True
            except (OSError, TimeoutError, http.client.HTTPException, json.JSONDecodeError) as exc:
                # Keep already received tokens so the caller can diagnose/recover from a partial generation.
                stream_error = f"{type(exc).__name__}: {exc}"
            out = {**{k: v for k, v in final.items() if k not in ("message", "_server_error")},
                   "message": {"content": "".join(text)}, "_stream_complete": complete,
                   "_stream_error": stream_error, "_thinking": "".join(thinking)}
            if "_server_error" in final:
                out["error"] = final["_server_error"]
            return out

    def chat(self, messages, schema=None, temperature=0.2, seed=None, max_tokens=2048, purpose="", on_token=None) -> LLMResult:
        payload: dict = {
            "model": self.model, "messages": messages, "stream": bool(on_token),
            "think": False,
            "options": {"temperature": temperature, "num_ctx": self.num_ctx, "num_predict": max_tokens},
            "logprobs": True, "keep_alive": self.keep_alive,
        }
        if seed is not None:
            payload["options"]["seed"] = seed
        if schema:
            payload["format"] = schema
        base_meta = {"temperature": temperature, "max_tokens": max_tokens}
        try:
            resp = self._post("/api/chat", payload, on_token)
        except urllib.error.HTTPError as e:
            # Keep the server's own message (e.g. "model 'x' not found"); the status alone is not actionable.
            try:
                raw = e.read().decode("utf-8", "replace")
            except Exception:
                raw = ""
            try:
                body = json.loads(raw)
                msg = str(body.get("error") or raw) if isinstance(body, dict) else raw
            except ValueError:
                msg = raw
            msg = " ".join((msg or str(e.reason or "")).split())[:300]
            return LLMResult(ok=False, error=f"ollama: HTTP {e.code}: {msg}", kind="http", http_status=e.code,
                             response_meta=base_meta)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            # HTTPException covers protocol failures such as IncompleteRead on the non-streaming path.
            return LLMResult(ok=False, error=f"ollama: {type(e).__name__}: {e}", kind="transport", response_meta=base_meta)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            return LLMResult(ok=False, error=f"ollama: invalid JSON response: {e}", kind="transport", response_meta=base_meta)
        if not isinstance(resp, dict):
            return LLMResult(ok=False, error="ollama: response must be a JSON object", kind="transport", response_meta=base_meta)
        if "error" in resp:
            return LLMResult(ok=False, error=f"ollama: {str(resp['error'])[:300]}", kind="server", response_meta=base_meta)
        message = resp.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            return LLMResult(ok=False, error="ollama: response is missing message.content", kind="transport",
                             response_meta=base_meta)
        text = message["content"]
        thinking = resp.get("_thinking")
        if not isinstance(thinking, str):
            thinking = message.get("thinking", "")
        if not isinstance(thinking, str):
            thinking = ""
        meta = {"done": resp.get("done"), "done_reason": resp.get("done_reason"),
                "stream_complete": resp.get("_stream_complete", True), "stream_error": resp.get("_stream_error", ""),
                "temperature": temperature,
                "max_tokens": max_tokens, "model": self.model,
                "thinking": thinking[:4000], "thinking_truncated": len(thinking) > 4000,
                "prompt_eval_count": resp.get("prompt_eval_count"), "eval_count": resp.get("eval_count")}
        lps = [float(x["logprob"]) for x in resp.get("logprobs", []) or []
               if isinstance(x, dict) and isinstance(x.get("logprob"), (int, float))]
        res = LLMResult(text=text, mean_logprob=(sum(lps) / len(lps)) if lps else None, response_meta=meta)
        from ..utilities.telemetry import from_ollama
        res.stats = from_ollama(resp, purpose or _purpose(schema), self.model, self.num_ctx)
        if meta["stream_complete"] is False or (resp.get("done") is False):
            res.ok, res.kind = False, "transport"
            res.error = "ollama: incomplete generation: " + (meta["stream_error"] or "Ollama stream ended without a done=true chunk")
        elif not text and thinking:
            res.ok, res.kind = False, "parse"
            res.error = "ollama: response contains thinking but no final content"
        elif resp.get("done_reason") == "length":
            # The reply hit the token limit: a distinct outcome, not a parse failure to retry unchanged.
            res.ok, res.kind = False, "truncated"
            res.error = (f"reply truncated: the model stopped at the reply limit of {max_tokens} tokens "
                         "(done_reason=length)")
        elif schema:
            try:
                res.data = extract_json(text)
                errs = validate(res.data, schema)
                if errs:
                    res.ok, res.kind, res.schema_errors = False, "schema", list(errs)
                    res.error = "schema validation failed: " + "; ".join(errs[:5])
            except ValueError as e:
                res.ok, res.kind, res.error = False, "parse", f"JSON extraction failed: {e}"
        res.stats.ok = res.ok
        if self.telemetry is not None:
            self.telemetry.record(res.stats)
        return res

    def embed(self, texts):
        try:
            return self._post("/api/embed", {"model": self.embed_model, "input": texts}).get("embeddings")
        except Exception:
            return None


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _http_error_text(e: urllib.error.HTTPError) -> str:
    try:
        raw = e.read().decode("utf-8", "replace")
    except Exception:
        raw = ""
    msg = ""
    try:
        body = json.loads(raw)
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("type") or "")
            elif err:
                msg = str(err)
            else:
                msg = str(body.get("message") or body.get("detail") or "")
    except ValueError:
        msg = raw
    return " ".join((msg or str(e.reason or "")).split())[:300]


class OpenAICompatLLM:
    """OpenAI-compatible ``/chat/completions`` client (stdlib only): hosted providers and local servers."""

    def __init__(self, model: str, url: str = "https://api.openai.com/v1", api_key: str = "",
                 num_ctx: int = 8192, timeout: int = 9000, telemetry=None, provider: str = "openai"):
        self.model, self.url = model, str(url).rstrip("/")
        self.api_key, self.num_ctx, self.timeout = api_key, num_ctx, timeout
        self.telemetry, self.provider = telemetry, provider
        self.embed_model = ""                 # embeddings stay optional/disabled for hosted providers
        self.window_cap: int | None = None

    def window(self) -> int:
        return min(self.num_ctx, self.window_cap) if self.window_cap else self.num_ctx

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(self, payload: dict, on_token=None) -> dict:
        req = urllib.request.Request(self.url + "/chat/completions", data=json.dumps(payload).encode(),
                                     headers=self._headers())
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            if not on_token:
                data = json.loads(r.read())
                return data if isinstance(data, dict) else {}
            text_parts: list[str] = []
            usage: dict = {}
            finish_reason = ""
            server_error = ""
            other_lines: list[str] = []
            saw_sse = False
            for raw_line in r:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    saw_sse = True
                    data_text = line[5:].strip()
                    if data_text == "[DONE]":
                        break
                    try:
                        d = json.loads(data_text)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(d, dict):
                        continue
                    if d.get("error"):
                        err = d["error"]
                        if isinstance(err, dict):
                            err = err.get("message") or err.get("type") or err
                        server_error = str(err)
                        break
                    usage_value = d.get("usage")
                    if isinstance(usage_value, dict):
                        usage = usage_value
                    for choice in d.get("choices") or []:
                        if not isinstance(choice, dict):
                            continue
                        delta = choice.get("delta")
                        if not isinstance(delta, dict):
                            delta = choice.get("message") if isinstance(choice.get("message"), dict) else {}
                        piece = _content_text(delta.get("content"))
                        if piece:
                            text_parts.append(piece)
                            on_token(piece)
                        if choice.get("finish_reason"):
                            finish_reason = str(choice["finish_reason"])
                else:
                    other_lines.append(line)
            if not saw_sse and other_lines:
                data = json.loads("\n".join(other_lines))
                if isinstance(data, dict):
                    if data.get("error"):
                        err = data["error"]
                        if isinstance(err, dict):
                            err = err.get("message") or err.get("type") or err
                        server_error = str(err)
                    else:
                        choices = data.get("choices") or []
                        if choices and isinstance(choices[0], dict):
                            msg = choices[0].get("message") or choices[0].get("delta") or {}
                            piece = _content_text(msg.get("content")) if isinstance(msg, dict) else ""
                            if piece:
                                text_parts.append(piece)
                                on_token(piece)
                            finish_reason = str(choices[0].get("finish_reason") or finish_reason)
                        if isinstance(data.get("usage"), dict):
                            usage = data["usage"]
            return {"_stream_text": "".join(text_parts), "_finish_reason": finish_reason, "_usage": usage,
                    "_server_error": server_error}

    def chat(self, messages, schema=None, temperature=0.2, seed=None, max_tokens=2048, purpose="", on_token=None) -> LLMResult:
        payload: dict = {"model": self.model, "messages": messages, "temperature": temperature,
                         "max_tokens": max_tokens, "stream": bool(on_token)}
        if seed is not None:
            payload["seed"] = seed
        if schema:
            payload["response_format"] = {"type": "json_object"}
        base_meta = {"temperature": temperature, "max_tokens": max_tokens, "model": self.model,
                     "provider": self.provider}
        t0 = time.time()
        first_at: list[float | None] = [None]

        def _on_token(piece: str):
            if first_at[0] is None:
                first_at[0] = time.time()
            if on_token is not None:
                on_token(piece)

        try:
            try:
                resp = self._request(payload, _on_token if on_token else None)
            except urllib.error.HTTPError as e:
                if e.code == 400 and ("response_format" in payload or "seed" in payload):
                    payload.pop("response_format", None)
                    payload.pop("seed", None)
                    resp = self._request(payload, _on_token if on_token else None)
                else:
                    raise
        except urllib.error.HTTPError as e:
            msg = _http_error_text(e)
            return LLMResult(ok=False, error=f"{self.provider}: HTTP {e.code}: {msg}", kind="http",
                             http_status=e.code, response_meta=base_meta)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            return LLMResult(ok=False, error=f"{self.provider}: {type(e).__name__}: {e}", kind="transport",
                             response_meta=base_meta)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            return LLMResult(ok=False, error=f"{self.provider}: invalid JSON response: {e}", kind="transport",
                             response_meta=base_meta)
        if resp.get("_server_error"):
            return LLMResult(ok=False, error=f"{self.provider}: {str(resp['_server_error'])[:300]}", kind="server",
                             response_meta=base_meta)
        if "_stream_text" in resp:
            text = str(resp.get("_stream_text") or "")
            finish_reason = str(resp.get("_finish_reason") or "")
            usage_value = resp.get("_usage")
            usage = usage_value if isinstance(usage_value, dict) else {}
        else:
            choices = resp.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                return LLMResult(ok=False, error=f"{self.provider}: response is missing choices", kind="transport",
                                 response_meta=base_meta)
            msg = choices[0].get("message")
            if not isinstance(msg, dict) or msg.get("content") is not None and not isinstance(msg.get("content"), (str, list)):
                return LLMResult(ok=False, error=f"{self.provider}: response is missing message.content",
                                 kind="transport", response_meta=base_meta)
            text = _content_text(msg.get("content"))
            finish_reason = str(choices[0].get("finish_reason") or "")
            usage_value = resp.get("usage")
            usage = usage_value if isinstance(usage_value, dict) else {}
        prompt_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
        comp_tokens = usage.get("completion_tokens", usage.get("output_tokens"))
        estimated = False
        if not isinstance(prompt_tokens, int) or isinstance(prompt_tokens, bool):
            prompt_tokens = max(1, sum(len(str(m.get("content") or "")) for m in messages) // 4)
            estimated = True
        if not isinstance(comp_tokens, int) or isinstance(comp_tokens, bool):
            comp_tokens = max(0, len(text) // 4)
            estimated = True
        total = max(time.time() - t0, 1e-6)
        if first_at[0] is not None:
            prompt_s = max(0.0, first_at[0] - t0)
            gen_s = max(total - prompt_s, 1e-6)
        else:
            prompt_s = total
            gen_s = total
        meta = {"finish_reason": finish_reason, "model": self.model, "temperature": temperature,
                "max_tokens": max_tokens, "provider": self.provider, "estimated_usage": estimated}
        res = LLMResult(text=text, response_meta=meta)
        from ..utilities.telemetry import CallStats
        res.stats = CallStats(purpose or _purpose(schema), self.model, prompt_tokens, comp_tokens,
                              0.0, prompt_s, gen_s, total, self.num_ctx)
        if finish_reason == "length":
            res.ok, res.kind = False, "truncated"
            res.error = f"reply truncated: the model stopped at the reply limit of {max_tokens} tokens"
        elif schema:
            try:
                res.data = extract_json(text)
                errs = validate(res.data, schema)
                if errs:
                    res.ok, res.kind, res.schema_errors = False, "schema", list(errs)
                    res.error = "schema validation failed: " + "; ".join(errs[:5])
            except ValueError as e:
                res.ok, res.kind, res.error = False, "parse", f"JSON extraction failed: {e}"
        res.stats.ok = res.ok
        if self.telemetry is not None:
            self.telemetry.record(res.stats)
        return res

    def embed(self, texts):
        if not self.embed_model:
            return None
        try:
            req = urllib.request.Request(self.url + "/embeddings", headers=self._headers(),
                                         data=json.dumps({"model": self.embed_model, "input": texts}).encode())
            with urllib.request.urlopen(req, timeout=min(self.timeout, 120)) as r:
                d = json.loads(r.read())
            items = d.get("data") if isinstance(d, dict) else None
            if not isinstance(items, list):
                return None
            return [x.get("embedding") for x in items if isinstance(x, dict)]
        except Exception:
            return None


class AnthropicLLM:
    """Anthropic Messages API client (stdlib only): native ``/messages`` endpoint with SSE streaming."""

    def __init__(self, model: str, url: str = "https://api.anthropic.com/v1", api_key: str = "",
                 num_ctx: int = 8192, timeout: int = 9000, telemetry=None, provider: str = "anthropic"):
        self.model, self.url = model, str(url).rstrip("/")
        self.api_key, self.num_ctx, self.timeout = api_key, num_ctx, timeout
        self.telemetry, self.provider = telemetry, provider
        self.embed_model = ""
        self.window_cap: int | None = None

    def window(self) -> int:
        return min(self.num_ctx, self.window_cap) if self.window_cap else self.num_ctx

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "anthropic-version": "2023-06-01"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        return headers

    def _request(self, payload: dict, on_token=None) -> dict:
        req = urllib.request.Request(self.url + "/messages", data=json.dumps(payload).encode(),
                                     headers=self._headers())
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            if not on_token:
                data = json.loads(r.read())
                return data if isinstance(data, dict) else {}
            text_parts: list[str] = []
            usage: dict = {}
            stop_reason = ""
            server_error = ""
            non_sse: list[str] = []
            saw_sse = False
            for raw_line in r:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    saw_sse = True
                    data_text = line[5:].strip()
                    if not data_text:
                        continue
                    try:
                        d = json.loads(data_text)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(d, dict):
                        continue
                    dtype = d.get("type")
                    if dtype == "error" or d.get("error"):
                        err = d.get("error")
                        if isinstance(err, dict):
                            err = err.get("message") or err.get("type") or err
                        server_error = str(err)
                        break
                    if dtype == "message_start":
                        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
                        usage_value = msg.get("usage")
                        u = usage_value if isinstance(usage_value, dict) else {}
                        if isinstance(u.get("input_tokens"), int):
                            usage["input_tokens"] = u["input_tokens"]
                    elif dtype == "content_block_delta":
                        delta = d.get("delta") if isinstance(d.get("delta"), dict) else {}
                        piece = delta.get("text")
                        if isinstance(piece, str) and piece:
                            text_parts.append(piece)
                            on_token(piece)
                    elif dtype == "message_delta":
                        delta = d.get("delta") if isinstance(d.get("delta"), dict) else {}
                        if delta.get("stop_reason"):
                            stop_reason = str(delta["stop_reason"])
                        usage_value = d.get("usage")
                        u = usage_value if isinstance(usage_value, dict) else {}
                        if isinstance(u.get("output_tokens"), int):
                            usage["output_tokens"] = u["output_tokens"]
                else:
                    non_sse.append(line)
            if not saw_sse and non_sse:
                data = json.loads("\n".join(non_sse))
                if isinstance(data, dict):
                    if data.get("error"):
                        err = data["error"]
                        if isinstance(err, dict):
                            err = err.get("message") or err.get("type") or err
                        server_error = str(err)
                    else:
                        text = "".join(_content_text(b.get("text")) if isinstance(b, dict) else ""
                                       for b in (data.get("content") or []))
                        if text:
                            text_parts.append(text)
                            on_token(text)
                        stop_reason = str(data.get("stop_reason") or stop_reason)
                        u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                        usage = u
            return {"_stream_text": "".join(text_parts), "_stop_reason": stop_reason, "_usage": usage,
                    "_server_error": server_error}

    def chat(self, messages, schema=None, temperature=0.2, seed=None, max_tokens=2048, purpose="", on_token=None) -> LLMResult:
        system_parts: list[str] = []
        convo: list[dict] = []
        for m in messages:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            content = m.get("content")
            if role == "system":
                text = _content_text(content)
                if text:
                    system_parts.append(text)
                continue
            if role not in ("user", "assistant"):
                role = "user"
            if isinstance(content, str):
                convo.append({"role": role, "content": content})
            elif isinstance(content, list):
                convo.append({"role": role, "content": content})
            else:
                convo.append({"role": role, "content": str(content or "")})
        payload: dict = {"model": self.model, "max_tokens": max_tokens, "temperature": temperature,
                         "messages": convo, "stream": bool(on_token)}
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        base_meta = {"temperature": temperature, "max_tokens": max_tokens, "model": self.model,
                     "provider": self.provider}
        t0 = time.time()
        first_at: list[float | None] = [None]

        def _on_token(piece: str):
            if first_at[0] is None:
                first_at[0] = time.time()
            if on_token is not None:
                on_token(piece)

        try:
            resp = self._request(payload, _on_token if on_token else None)
        except urllib.error.HTTPError as e:
            msg = _http_error_text(e)
            return LLMResult(ok=False, error=f"{self.provider}: HTTP {e.code}: {msg}", kind="http",
                             http_status=e.code, response_meta=base_meta)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            return LLMResult(ok=False, error=f"{self.provider}: {type(e).__name__}: {e}", kind="transport",
                             response_meta=base_meta)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            return LLMResult(ok=False, error=f"{self.provider}: invalid JSON response: {e}", kind="transport",
                             response_meta=base_meta)
        if resp.get("_server_error"):
            return LLMResult(ok=False, error=f"{self.provider}: {str(resp['_server_error'])[:300]}", kind="server",
                             response_meta=base_meta)
        if "_stream_text" in resp:
            text = str(resp.get("_stream_text") or "")
            stop_reason = str(resp.get("_stop_reason") or "")
            usage_value = resp.get("_usage")
            usage = usage_value if isinstance(usage_value, dict) else {}
        else:
            blocks = resp.get("content")
            if not isinstance(blocks, list):
                return LLMResult(ok=False, error=f"{self.provider}: response is missing content", kind="transport",
                                 response_meta=base_meta)
            text = "".join(_content_text(b.get("text")) if isinstance(b, dict) else "" for b in blocks)
            stop_reason = str(resp.get("stop_reason") or "")
            usage_value = resp.get("usage")
            usage = usage_value if isinstance(usage_value, dict) else {}
        prompt_tokens = usage.get("input_tokens")
        comp_tokens = usage.get("output_tokens")
        estimated = False
        if not isinstance(prompt_tokens, int) or isinstance(prompt_tokens, bool):
            raw_prompt = "\n".join(system_parts + [str(m.get("content") or "") for m in convo])
            prompt_tokens = max(1, len(raw_prompt) // 4)
            estimated = True
        if not isinstance(comp_tokens, int) or isinstance(comp_tokens, bool):
            comp_tokens = max(0, len(text) // 4)
            estimated = True
        total = max(time.time() - t0, 1e-6)
        if first_at[0] is not None:
            prompt_s = max(0.0, first_at[0] - t0)
            gen_s = max(total - prompt_s, 1e-6)
        else:
            prompt_s = total
            gen_s = total
        meta = {"stop_reason": stop_reason, "model": self.model, "temperature": temperature,
                "max_tokens": max_tokens, "provider": self.provider, "estimated_usage": estimated}
        res = LLMResult(text=text, response_meta=meta)
        from ..utilities.telemetry import CallStats
        res.stats = CallStats(purpose or _purpose(schema), self.model, prompt_tokens, comp_tokens,
                              0.0, prompt_s, gen_s, total, self.num_ctx)
        if stop_reason == "max_tokens":
            res.ok, res.kind = False, "truncated"
            res.error = f"reply truncated: the model stopped at the reply limit of {max_tokens} tokens"
        elif schema:
            try:
                res.data = extract_json(text)
                errs = validate(res.data, schema)
                if errs:
                    res.ok, res.kind, res.schema_errors = False, "schema", list(errs)
                    res.error = "schema validation failed: " + "; ".join(errs[:5])
            except ValueError as e:
                res.ok, res.kind, res.error = False, "parse", f"JSON extraction failed: {e}"
        res.stats.ok = res.ok
        if self.telemetry is not None:
            self.telemetry.record(res.stats)
        return res

    def embed(self, texts):
        return None


class ScriptedLLM:
    """Deterministic LLM for tests/offline dry-runs. Items: dict/list (-> JSON), str, or callable(messages, schema)."""

    def __init__(self, script: list[Any]):
        self.script, self.calls = list(script), []
        self.model, self.num_ctx, self.telemetry = "scripted", 8192, None

    def chat(self, messages, schema=None, temperature=0.2, seed=None, max_tokens=2048, purpose="", on_token=None) -> LLMResult:
        self.calls.append({"messages": messages, "schema": schema, "temperature": temperature})
        item = self.script.pop(0) if len(self.script) > 1 else (self.script[0] if self.script else {})
        if callable(item):
            item = item(messages, schema)
        if isinstance(item, (dict, list)):
            res = LLMResult(text=json.dumps(item), data=item)
        else:
            res = LLMResult(text=str(item))
            if schema:
                try:
                    res.data = extract_json(res.text)
                except ValueError as e:
                    res.ok, res.error, res.kind = False, str(e), "parse"
        if schema and res.ok:
            errs = validate(res.data, schema)
            if errs:
                res.ok, res.error, res.kind, res.schema_errors = False, "; ".join(errs[:3]), "schema", list(errs)
        if on_token:
            on_token(res.text)
        return res

    def embed(self, texts):
        return None
