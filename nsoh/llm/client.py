from __future__ import annotations

import http.client
import json
import re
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
        lps = [x.get("logprob") for x in resp.get("logprobs", []) or []
               if isinstance(x, dict) and x.get("logprob") is not None]
        res = LLMResult(text=text, mean_logprob=(sum(lps) / len(lps)) if lps else None, response_meta=meta)
        from ..telemetry import from_ollama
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
