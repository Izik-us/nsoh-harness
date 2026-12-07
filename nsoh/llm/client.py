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
                 embed_model: str = "nomic-embed-text", timeout: int = 900, telemetry=None, repo=None):
        self.model, self.url, self.num_ctx = model, url.rstrip("/"), num_ctx
        self.embed_model, self.timeout, self.telemetry = embed_model, timeout, telemetry
        self.repo = repo

    def _remote_endpoint_approved(self) -> bool:
        if self.repo is None:
            return True
        from ..config import remote_model_approved
        return remote_model_approved(self.repo, self.url)

    def _post(self, path: str, payload: dict, on_token=None) -> dict:
        req = urllib.request.Request(self.url + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            if not on_token:
                return json.loads(r.read())
            text, final = [], {}
            complete = False
            stream_error = ""
            try:
                for line in r:
                    if not line.strip():
                        continue
                    d = json.loads(line)
                    piece = d.get("message", {}).get("content", "")
                    if piece:
                        text.append(piece)
                        on_token(piece)
                    if d.get("done") is True:
                        final, complete = d, True
            except (OSError, TimeoutError, http.client.HTTPException, json.JSONDecodeError) as exc:
                # Keep already received tokens so the caller can diagnose/recover from a partial generation.
                stream_error = f"{type(exc).__name__}: {exc}"
            return {**{k: v for k, v in final.items() if k != "message"},
                    "message": {"content": "".join(text)}, "_stream_complete": complete,
                    "_stream_error": stream_error}

    def chat(self, messages, schema=None, temperature=0.2, seed=None, max_tokens=2048, purpose="", on_token=None) -> LLMResult:
        if not self._remote_endpoint_approved():
            return LLMResult(ok=False, error="remote model endpoint is not approved for this repository; approve it in the interactive NSOH session before sending source code")
        payload: dict = {
            "model": self.model, "messages": messages, "stream": bool(on_token),
            "options": {"temperature": temperature, "num_ctx": self.num_ctx, "num_predict": max_tokens},
            "logprobs": True,
        }
        if seed is not None:
            payload["options"]["seed"] = seed
        if schema:
            payload["format"] = schema
        try:
            resp = self._post("/api/chat", payload, on_token)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return LLMResult(ok=False, error=f"ollama: {e}", response_meta={"temperature": temperature, "max_tokens": max_tokens})
        except json.JSONDecodeError as e:
            return LLMResult(ok=False, error=f"ollama: invalid JSON response: {e}",
                             response_meta={"temperature": temperature, "max_tokens": max_tokens})
        if not isinstance(resp, dict):
            return LLMResult(ok=False, error="ollama: response must be a JSON object")
        if "error" in resp:
            return LLMResult(ok=False, error=f"ollama: {str(resp['error'])[:200]}")
        message = resp.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            return LLMResult(ok=False, error="ollama: response is missing message.content")
        text = message["content"]
        meta = {"done": resp.get("done"), "done_reason": resp.get("done_reason"),
                "stream_complete": resp.get("_stream_complete", True), "stream_error": resp.get("_stream_error", ""),
                "temperature": temperature,
                "max_tokens": max_tokens, "model": self.model,
                "prompt_eval_count": resp.get("prompt_eval_count"), "eval_count": resp.get("eval_count")}
        lps = [x.get("logprob") for x in resp.get("logprobs", []) or []
               if isinstance(x, dict) and x.get("logprob") is not None]
        res = LLMResult(text=text, mean_logprob=(sum(lps) / len(lps)) if lps else None, response_meta=meta)
        from ..telemetry import from_ollama
        res.stats = from_ollama(resp, purpose or _purpose(schema), self.model, self.num_ctx)
        if meta["stream_complete"] is False or (resp.get("done") is False):
            res.ok, res.error = False, ("incomplete generation: " + (meta["stream_error"] or "Ollama stream ended without a done=true chunk"))
        elif schema:
            try:
                res.data = extract_json(text)
                errs = validate(res.data, schema)
                if errs:
                    res.ok, res.error = False, "schema validation failed: " + "; ".join(errs[:5])
            except ValueError as e:
                res.ok, res.error = False, f"JSON extraction failed: {e}"
        res.stats.ok = res.ok
        if self.telemetry is not None:
            self.telemetry.record(res.stats)
        return res

    def embed(self, texts):
        if not self._remote_endpoint_approved():
            return None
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
                    res.ok, res.error = False, str(e)
        if schema and res.ok:
            errs = validate(res.data, schema)
            if errs:
                res.ok, res.error = False, "; ".join(errs[:3])
        if on_token:
            on_token(res.text)
        return res

    def embed(self, texts):
        return None
