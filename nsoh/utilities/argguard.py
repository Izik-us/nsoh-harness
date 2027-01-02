"""Argument guard: make a model reply valid when its meaning is unambiguous, and tell it EXACTLY what is valid when it is not.

Small local models usually fail the agent contract in one of a few boring ways: a renamed argument (`type` for
`cell_type`), a decorative extra key (`title` on a tool that has none), a wrong-case enum value (`Code`), a number sent as
a string, a missing `thought`, or the tool call put at the top level. None of these needs another 70-second CPU
generation: the harness can repair them deterministically, tell the model what it did, and move on.

What cannot be repaired safely (a missing value, an ambiguous key, an unknown tool) is explained with the tool's real
signature, the exact problem per argument and a copyable valid call, so the next attempt is not a blind resample.

Everything here is pure (no I/O), schema-driven (it reads the tool's own JSON schema, so it cannot drift from what the
validator enforces) and conservative: when two candidates fit, nothing is guessed.
"""
from __future__ import annotations

from typing import Any, cast
import difflib
import json
import re

from ..core.toolbook import ALIASES, short_args
from ..llm.client import validate

# Names small models commonly use for a parameter -> the real parameter name. Only consulted when the tool really has the
# target parameter and it is not already supplied, so a synonym can never create an argument the tool does not declare.
SYNONYMS: dict[str, tuple[str, ...]] = {
    "cell_type": ("type", "kind", "cell_kind", "celltype", "cell_format", "format", "cell"),
    "source": ("content", "contents", "code", "text", "body", "cell_source", "new_source", "new_content", "cell_content",
               "lines", "markdown", "new_code"),
    "position": ("index", "pos", "at", "insert_at", "insert_position", "insert_index", "location", "cell_position"),
    "path": ("file", "file_path", "filepath", "filename", "file_name", "notebook", "notebook_path", "nb", "nb_path",
             "relative_path", "notebook_file"),
    "read_receipt": ("receipt", "cell_read_receipt", "cell_receipt", "read_token", "token"),
    "cell_id": ("id", "cellid", "cell_identifier"),
    "cell_index": ("index", "cellindex", "idx", "cell_number", "cell_position"),
    "search": ("old", "old_str", "old_text", "old_string", "find", "original", "before", "old_code"),
    "replace": ("new", "new_str", "new_text", "new_string", "replacement", "with", "after", "new_code"),
    "file": ("path", "file_path", "filepath", "filename"),
    "edits": ("changes", "patches", "replacements", "edit", "modifications"),
    "input_values": ("inputs", "input", "stdin", "input_data", "answers"),
    "timeout": ("timeout_seconds", "seconds", "time_limit", "timeout_s"),
    "title": ("description", "summary", "commit_message", "message"),
}
# Decorative keys models attach to calls. Dropped (with a note) only from objects whose schema forbids extras and only
# when no declared parameter could be meant by them.
HARMLESS_EXTRAS = {"title", "description", "reason", "explanation", "comment", "comments", "note", "notes", "rationale",
                   "thought", "summary", "message", "purpose", "why", "details", "name", "label"}
# Enum values a model says when it means one of the schema's enum members.
ENUM_SYNONYMS = {"py": "code", "python": "code", "script": "code", "codecell": "code", "md": "markdown", "text": "markdown",
                 "markdowncell": "markdown", "txt": "raw", "plain": "raw", "rawcell": "raw", "nbconvert": "raw",
                 "sandbox": "sandbox", "repo": "repo"}
ARG_KEYS = ("arguments", "parameters", "params", "input", "inputs", "tool_input", "tool_args", "kwargs")
FINAL_SCHEMA = {"type": "object", "required": ["answer"], "properties": {"answer": {"type": "string"}}}


def _norm(key) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(key))
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _synonym_names(target: str) -> set[str]:
    return {_norm(x) for x in tuple(SYNONYMS.get(target, ())) + tuple(ALIASES.get(target, ()))}


def match_key(key: str, props: dict, present) -> str | None:
    """The one declared, not-yet-supplied parameter `key` can only mean; None when there is none or it is ambiguous."""
    cand = [c for c in props if c not in present]
    nk = _norm(key)
    if not cand or not nk:
        return None
    for step in (
        lambda c: _norm(c) == nk,                                              # case / separator variants
        lambda c: nk in _synonym_names(c),                                     # known synonyms
        lambda c: len(nk) >= 3 and (_norm(c).endswith(nk) or _norm(c).startswith(nk)),                 # type -> cell_type
        lambda c: len(_norm(c)) >= 4 and (nk.endswith(_norm(c)) or nk.startswith(_norm(c))),           # notebookpath -> path
    ):
        hits = [c for c in cand if step(c)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return None                                                         # ambiguous: never guess
    close = difflib.get_close_matches(nk, [_norm(c) for c in cand], n=2, cutoff=0.82)
    if len(close) == 1:
        hits = [c for c in cand if _norm(c) == close[0]]
        return hits[0] if len(hits) == 1 else None
    return None


# ----------------------------------------------------------------------------------------------- value repair
def _join_lines(items: list[str]) -> str:
    body = items[:-1]
    return "".join(items) if body and all(x.endswith("\n") for x in body) else "\n".join(items)


def _repair_value(value, schema: dict, notes: list[str], where: str):
    if not isinstance(schema, dict):
        return value
    enum = schema.get("enum")
    if enum and isinstance(value, str) and value not in enum:
        low = value.strip().lower()
        pick = next((e for e in enum if isinstance(e, str) and e.lower() == low), None)
        if pick is None:
            mapped = ENUM_SYNONYMS.get(_norm(low))
            pick = mapped if mapped in enum else None
        if pick is not None:
            notes.append(f"{where or 'value'}: {value!r} -> {pick!r}")
            return pick
        return value
    t = schema.get("type")
    if t == "object" and isinstance(value, dict):
        return _repair_object(value, schema, notes, where)
    if t == "array":
        item_schema = schema.get("items") or {}
        if isinstance(value, dict) and item_schema.get("type") == "object":
            notes.append(f"{where or 'value'}: wrapped a single object in an array")
            value = [value]
        elif isinstance(value, str) and item_schema.get("type") == "string":
            notes.append(f"{where or 'value'}: wrapped a single string in an array")
            value = [value]
        if isinstance(value, list):
            return [_repair_value(v, item_schema, notes, f"{where}[{i}]") for i, v in enumerate(value)]
        return value
    if t == "string" and isinstance(value, list) and value and all(isinstance(x, str) for x in value):
        notes.append(f"{where or 'value'}: joined a list of lines into one string")
        return _join_lines(value)
    if t == "integer":
        if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
            notes.append(f"{where or 'value'}: {value!r} -> integer")
            return int(value)
        if isinstance(value, float) and not isinstance(value, bool) and value.is_integer():
            return int(value)
    if t == "number" and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return value
    if t == "boolean" and isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return value


def _repair_object(obj: dict, schema: dict, notes: list[str], where: str = "") -> dict:
    props = schema.get("properties") or {}
    if not props:
        return obj
    out = dict(obj)
    strict = schema.get("additionalProperties") is False
    required = set(schema.get("required") or ())
    for key in [k for k in out if k not in props]:
        target = match_key(key, props, out)
        if target is not None and (strict or target in required):
            out[target] = out.pop(key)
            notes.append(f"renamed `{key}` -> `{target}`{(' in ' + where) if where else ''}")
        elif strict and _norm(key) in HARMLESS_EXTRAS:
            out.pop(key)
            notes.append(f"dropped unsupported argument `{key}`{(' in ' + where) if where else ''}")
    for key, sub in props.items():
        if key in out:
            out[key] = _repair_value(out[key], sub, notes, f"{where}.{key}" if where else key)
    return out


def repair_args(spec, args) -> tuple[dict, list[str]]:
    """Repair one tool call's arguments against the tool's own schema. `spec` is the registry Tool, or None for `final`."""
    notes: list[str] = []
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
        except ValueError:
            return args, notes
        if isinstance(parsed, dict):
            args, _ = parsed, notes.append("arguments were a JSON string; parsed it")
    if not isinstance(args, dict):
        return args, notes
    schema = spec.json_schema(for_model=True) if spec is not None else FINAL_SCHEMA
    return _repair_object(args, schema, notes), notes


# ----------------------------------------------------------------------------------------------- whole-reply repair
def _fix_tool_name(name, names: list[str]) -> str | None:
    if not isinstance(name, str) or name in names or name == "final":
        return None
    nk = _norm(name)
    exact = [n for n in names + ["final"] if _norm(n) == nk]
    if len(exact) == 1:
        return exact[0]
    close = difflib.get_close_matches(nk, [_norm(n) for n in names], n=2, cutoff=0.88)
    if len(close) == 1:
        hits = [n for n in names if _norm(n) == close[0]]
        return hits[0] if len(hits) == 1 else None
    return None


def _repair_call(call, reg, notes: list[str], label: str, repair_arguments: bool = True):
    if not isinstance(call, dict):
        return call
    call = dict(call)
    if "args" not in call:
        for k in ARG_KEYS:
            if isinstance(call.get(k), (dict, str)):
                call["args"] = call.pop(k)
                notes.append(f"{label}: renamed `{k}` -> `args`")
                break
    fixed = _fix_tool_name(call.get("tool"), reg.names())
    if fixed:
        notes.append(f"{label}: tool name {call['tool']!r} -> {fixed!r}")
        call["tool"] = fixed
    tool = call.get("tool")
    spec = reg.tools.get(tool) if isinstance(tool, str) else None
    if "args" not in call and (tool == "final" or spec is not None):
        required = [k for k, (_, req, _) in spec.params.items() if req] if spec is not None else ["answer"]
        if not required:
            call["args"] = {}                                    # a no-argument tool needs no arguments key
    if repair_arguments and "args" in call and (spec is not None or tool == "final"):
        call["args"], arg_notes = repair_args(spec, call["args"])
        notes += [f"{label}: {n}" for n in arg_notes]
    return call


def repair_reply(data, reg, repair_arguments: bool = True) -> tuple[object, list[str]]:
    """Fix the OUTER reply shape and every call in it. Returns (reply, notes). Non-dicts are returned untouched.
    repair_arguments=False leaves each call's argument names/values alone (the caller repairs them with repair_args)."""
    if not isinstance(data, dict):
        return data, []
    data, notes = dict(data), []
    if "action" not in data and isinstance(data.get("tool"), str):
        call = {"tool": data.pop("tool")}
        for k in ("args",) + ARG_KEYS:
            if k in data:
                call["args"] = data.pop(k)
                break
        data["action"] = call
        notes.append("the tool call was at the top level; moved it under `action`")
    if isinstance(data.get("action"), str) and (data["action"] in reg.names() or data["action"] == "final"):
        call = {"tool": data["action"]}
        for k in ("args",) + ARG_KEYS:
            if k in data:
                call["args"] = data.pop(k)
                break
        data["action"] = call
        notes.append("`action` was a bare tool name; made it an object with `tool` and `args`")
    if "action" in data:
        data["action"] = _repair_call(data["action"], reg, notes, "action", repair_arguments)
    if isinstance(data.get("also"), list):
        data["also"] = [_repair_call(c, reg, notes, f"also[{i}]", repair_arguments) for i, c in enumerate(data["also"])]
    elif "also" in data and data["also"] in (None, "", {}):
        data.pop("also")
    if "thought" not in data or data["thought"] is None:
        data["thought"] = ""
        notes.append("`thought` was missing; set it to an empty string")
    elif not isinstance(data["thought"], str):
        data["thought"] = str(data["thought"])
    if "graph" in data and not isinstance(data["graph"], list):
        data["graph"] = [] if data["graph"] in (None, "", {}) else [data["graph"]]
    return data, notes


# ----------------------------------------------------------------------------------------------- diagnostics
def _type_label(spec, key: str) -> str:
    typ, _, desc = spec.params[key]
    param_schema = spec.param_schemas.get(key)
    enum = cast(dict[str, Any], param_schema).get("enum") if isinstance(param_schema, dict) else None
    return ("one of " + ", ".join(map(str, enum))) if enum else typ


def _placeholder(schema: dict):
    if schema.get("enum"):
        return schema["enum"][0]
    return {"integer": 0, "number": 0, "boolean": False, "array": [], "object": {}}.get(schema.get("type"), "...")


def _example_args(spec, args: dict, renames: dict) -> dict:
    schema = spec.json_schema(for_model=True)
    props_value = schema.get("properties")
    props, ex = (props_value if isinstance(props_value, dict) else {}), {}
    given = {renames.get(k, k): v for k, v in args.items()}
    for k in props:
        if k in given and k in spec.params:
            ex[k] = given[k]
        elif spec.params[k][1]:
            ex[k] = _placeholder(props[k])
    return short_args(ex, max_value=60)


def _call_problems(spec, args: dict) -> tuple[list[str], dict]:
    """-> (one human line per problem, {wrong key: right key} renames it can name)."""
    schema = spec.json_schema(for_model=True)
    props = schema.get("properties", {})
    lines, renames = [], {}
    unknown = [k for k in args if k not in props]
    missing = [k for k in schema.get("required", []) if k not in args]
    for k in unknown:
        target = match_key(k, {m: props[m] for m in missing} or props, args) or match_key(k, props, args)
        if target:
            renames[k] = target
            lines.append(f"`{k}` is not an argument of {spec.name}. For that meaning the argument is named `{target}`"
                         f" ({_type_label(spec, target)}). Rename it.")
        else:
            lines.append(f"`{k}` is not an argument of {spec.name}. Remove it.")
    for k in missing:
        if k in renames.values():
            continue
        lines.append(f"required argument `{k}` is missing ({_type_label(spec, k)}): {spec.params[k][2]}.")
    skip = ("additional property not allowed", ": missing")
    for err in validate(args, schema, "args"):
        if not any(s in err for s in skip):
            lines.append(err.replace("args.", "argument ", 1) if err.startswith("args.") else err)
    return lines, renames


def explain_failure(reg, data, errors=()) -> tuple[str, str | None, bool]:
    """A tool-specific recovery block for a reply that failed validation.

    Returns (text, failing tool name or None, failing call was in `also`). The tool name is only given for a REAL tool
    whose arguments were wrong, so the harness can narrow the next decoding schema to it."""
    template = ('{"thought":"<one short sentence>","graph":[],"action":{"tool":"<tool>","args":{<only that tool\'s arguments>}}}')
    if not isinstance(data, dict) or not isinstance(data.get("action"), dict):
        why = "; ".join(errors[:3]) or "the reply was not a JSON object with `thought` and `action`"
        return (f"Problem: {why}.\nThe reply shape is exactly: {template}\nValid tool names: "
                + ", ".join(reg.names() + ["final"]) + "."), None, False
    calls = [("action", data["action"], False)] + [(f"also[{i}]", c, True) for i, c in enumerate(data.get("also") or [])
                                                    if isinstance(c, dict)]
    for label, call, in_also in calls:
        tool, args = call.get("tool"), call.get("args")
        if tool == "final":
            if not isinstance(args, dict) or not isinstance(args.get("answer"), str):
                return ('Problem: the `final` action needs args {"answer": "<your answer as one string>"}.', None, False)
            continue
        spec = reg.tools.get(tool) if isinstance(tool, str) else None
        if spec is None:
            close = difflib.get_close_matches(str(tool), reg.names(), n=3, cutoff=0.4)
            hint = f" Closest: {', '.join(close)}." if close else ""
            return (f"Problem: `{tool}` ({label}) is not a tool.{hint} Valid tool names: "
                    + ", ".join(reg.names() + ["final"]) + ".", None, False)
        if not isinstance(args, dict):
            return (f"Problem: `args` of {spec.name} must be a JSON object. Signature: {spec.spec().split(' — ')[0]}", spec.name, in_also)
        problems, renames = _call_problems(spec, args)
        if not problems:
            continue
        example = {"thought": "<one short sentence>", "graph": [], "action": {"tool": spec.name, "args": _example_args(spec, args, renames)}}
        text = (f"Problem in the `{spec.name}` call ({label}). Argument names are exact; this is the only valid signature:\n"
                f"  {spec.spec().split(' — ')[0]}\n"
                + "\n".join(f"- {p}" for p in problems[:6])
                + "\nCopy this shape and put your own values in it:\n" + json.dumps(example, ensure_ascii=False))
        return text, spec.name, in_also
    why = "; ".join(errors[:3]) or "the reply does not match the contract"
    return f"Problem: {why}.\nThe reply shape is exactly: {template}", None, False
