"""Typed tool registry. Works with ANY model: calls are decoded under a JSON schema (no native tool-calling needed)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..llm.client import validate
from ..utilities.util import clip


@dataclass
class ToolContext:
    ws: Any                       # Workspace
    mem: Any                      # MemoryManager
    cfg: Any
    llm: Any = None
    got: Any = None               # ThoughtGraph (agent sessions)
    perms: Any = None             # Permissions (shell approval policy); None = deny anything that needs approval
    session: Any = None           # Session (full step history for recall_step)
    ask: Any = None               # callable(question, options) -> str : talk to the human
    emit: Any = None              # callable(kind, data) : live events (shell output lines)
    task: str = ""                # the user's request, so reads can focus on what it names
    view_chars: int = 0           # characters of one tool result the model currently sees (0 = unknown)
    editor: Any = None            # callable(method, params) -> dict : live Neovim editor bridge


@dataclass
class ToolResult:
    ok: bool
    output: str
    facts: list = field(default_factory=list)      # [(text, [files])] -> verified-fact ledger
    relations: list = field(default_factory=list)  # [(subject, verb, object, [files])] -> learned relationships
    display: str | None = None                     # untruncated output for the terminal (the model may see less)
    mutated: bool | None = None                    # did this call change state? (None = infer from tool.readonly)
    streamed: bool = False                         # output was already shown live
    reads: list = field(default_factory=list)      # [(path, first_line, last_line)] source lines this result shows
    receipt: dict = field(default_factory=dict)    # structured outcome (e.g. {"committed": True, "verdicts": {...}})


@dataclass
class Tool:
    name: str
    description: str
    params: dict                  # name -> (type, required, description)
    fn: Callable[[dict, ToolContext], ToolResult]
    readonly: bool = True
    local_only: bool = False      # needs a live session/user: never exposed through MCP
    model_required_one_of: tuple[str, ...] = ()  # exactly one named field is required in model-generated calls
    param_schemas: dict[str, dict] = field(default_factory=dict)  # optional full JSON Schema overrides per parameter

    def spec(self) -> str:
        a, emitted_group = [], False
        selector_fields = set(self.model_required_one_of)
        for k, (typ, required, _) in self.params.items():
            if k in selector_fields:
                if not emitted_group:
                    alternatives = " OR ".join(
                        f"{field}: {self.params[field][0]}" for field in self.model_required_one_of
                    )
                    a.append(f"one of ({alternatives})")
                    emitted_group = True
                continue
            enum = (self.param_schemas.get(k) or {}).get("enum")
            shown = "|".join(f'"{x}"' for x in enum) if enum else typ
            a.append(f"{k}{'' if required else '?'}: {shown}")
        return f"{self.name}({', '.join(a)}) — {self.description}"

    def json_schema(self, for_model: bool = False) -> dict:
        """Return the runtime schema, optionally strengthened for model-generated calls."""
        properties = {}
        for k, (typ, _, description) in self.params.items():
            spec = {"type": typ if typ in ("integer", "number", "array", "object", "boolean") else "string",
                    "description": description}
            if k in self.param_schemas:
                spec = {**self.param_schemas[k], "description": description}
            elif typ == "array":
                spec["items"] = {
                    "edits": {"type": "object", "required": ["file", "search", "replace"],
                              "properties": {"file": {"type": "string"}, "search": {"type": "string"},
                                             "replace": {"type": "string"}}, "additionalProperties": False},
                    "expand": {"type": "object", "required": ["symbol"],
                               "properties": {"symbol": {"type": "string"}, "rel": {"type": "string"}},
                               "additionalProperties": False},
                }.get(k, {"type": "string"})
            properties[k] = spec
        schema = {"type": "object", "properties": properties,
                  "required": [k for k, (_, req, _) in self.params.items() if req],
                  "additionalProperties": False}
        if for_model and self.model_required_one_of:
            # Keep the runtime schema backward-compatible so the handler can
            # resolve trusted session receipts for legacy selector-less calls.
            # The model-facing schema must not permit selector omission.
            schema["oneOf"] = [
                {"type": "object", "required": [field]}
                for field in self.model_required_one_of
            ]
        return schema


def _coerce(v, t: str):
    if t == "integer" and isinstance(v, bool):
        return v
    if t == "integer" and isinstance(v, str) and v.strip().lstrip("-").isdigit():
        try:                    # isdigit() admits "--5" and superscripts that int() rejects
            return int(v)
        except ValueError:
            return v
    if t == "number" and isinstance(v, str):
        try:
            n = float(v)
            return n
        except ValueError:
            return v
    if t == "array" and isinstance(v, str):
        return [v]
    if t == "string" and isinstance(v, (int, float)):
        return str(v)
    return v


def recall_page_chars(view_chars: int = 0, default: int = 6400) -> int:
    """Page size of recall_step: never larger than what the model can currently see of one tool result."""
    if not view_chars or view_chars <= 0:
        return default
    return max(400, min(default, int(view_chars) - 300))


def page_bounds(body: str, size: int) -> list[tuple[int, int]]:
    """Split into pages of at most `size` chars, ending each page after a newline when one is in its second half."""
    bounds, lo = [], 0
    while lo < len(body) or not bounds:
        hi = min(len(body), lo + size)
        if hi < len(body):
            nl = body.rfind("\n", lo + size // 2, hi)
            if nl >= 0:
                hi = nl + 1
        bounds.append((lo, hi))
        if hi <= lo:
            break
        lo = hi
    return bounds


_PY = {"string": str, "number": (int, float), "integer": int, "array": list, "object": dict, "boolean": bool}


class Registry:
    def __init__(self, tools=()):
        self.tools: dict[str, Tool] = {t.name: t for t in tools}

    def register(self, t: Tool):
        self.tools[t.name] = t

    def names(self) -> list[str]:
        return sorted(self.tools)

    def specs(self, names=None) -> str:
        return "\n".join(self.tools[n].spec() for n in (names or self.names()))

    def call(self, name: str, args: dict, ctx: ToolContext, max_chars: int | None = None) -> ToolResult:
        t = self.tools.get(name)
        if t is None:
            return ToolResult(False, f"unknown tool {name!r}; available: {', '.join(self.names())}")
        if not isinstance(args, dict):
            return ToolResult(False, f"bad arguments for {name}: expected an object")
        args = dict(args or {})
        unknown = sorted(set(args) - set(t.params))
        errs = [f"unknown argument(s): {', '.join(unknown)}"] if unknown else []
        for k, (typ, req, _) in t.params.items():
            if k in args:
                args[k] = _coerce(args[k], typ)
                if (not isinstance(args[k], _PY.get(typ, object))
                        or (typ == "integer" and isinstance(args[k], bool))):
                    errs.append(f"`{k}` must be {typ}")
            elif req:
                errs.append(f"missing required `{k}`")
        if errs:
            return ToolResult(False, f"bad arguments for {name}: {'; '.join(errs)}. Signature: {t.spec()}")
        schema_errs = validate(args, t.json_schema())
        if schema_errs:
            return ToolResult(False, f"bad arguments for {name}: {'; '.join(schema_errs[:3])}. Signature: {t.spec()}")
        try:
            r = t.fn(args, ctx)
        except Exception as e:  # a crashing tool must not kill the agent loop
            return ToolResult(False, f"{name} crashed: {type(e).__name__}: {e}")
        if max_chars:                       # callers that must bound output (MCP) say so; the terminal never does
            r.output = clip(r.output, max_chars)
        return r
