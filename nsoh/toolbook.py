"""ToolBook: the harness learns, per tool and per repository, which arguments produce valid, meaningful results.

Three jobs, all deterministic (no extra model calls):

NORMALISE  models mis-name arguments (`file_path` for `path`, `symbol_name` for `symbol`) and mis-format values
           (backslash paths on Windows, `` `add()` ``, absolute paths). Fix them before the tool runs and say so.
LEARN      every call is recorded: ok / useful / empty, which argument keys were used, which exact argument sets
           worked, which error signatures keep recurring. Persisted in `.nsoh/toolbook.json`, bootstrapped from
           old sessions (`nsoh learn`), so knowledge survives restarts and grows instead of being rewritten (the
           ACE "grow-and-refine" principle: itemised counters, never a lossy summary).
TEACH      render a small TOOL PLAYBOOK block (success rate, a proven argument example, the top pitfall) for the prompt
           and answer `tool_help(tool)` with the same facts.
"""
from __future__ import annotations

import re
import time
from pathlib import Path, PureWindowsPath

from .textio import read_json, write_json

ALIASES = {
    "symbol": ["symbol_name", "name", "function", "func", "qualname", "symbol_id", "id", "fn", "method", "class", "target", "ref",
               "reference", "identifier", "function_name", "class_name", "import_path", "module_path"],
    "path": ["file", "file_path", "filepath", "filename", "file_name", "dir", "directory", "folder", "relative_path", "module"],
    "query": ["q", "text", "search", "keywords", "term", "search_query", "keyword", "question"],
    "pattern": ["regex", "regexp", "re", "expr", "expression", "search", "query"],
    "command": ["cmd", "command_line", "shell_command", "script", "bash", "run"],
    "start": ["start_line", "line_start", "from", "begin", "first_line", "line"],
    "end": ["end_line", "line_end", "to", "last_line", "stop"],
    "code": ["python", "source", "snippet", "script", "expression", "python_code"],
    "answer": ["result", "summary", "text", "response", "message", "final_answer"],
    "n": ["step", "step_number", "index", "number", "step_id"],
    "paths": ["path", "files", "tests", "test_paths", "file", "test_file"],
    "question": ["q", "prompt", "text", "query"],
    "note": ["text", "content", "memory", "fact"],
    "content": ["text", "body", "file_content", "contents", "code", "source"],
    "focus": ["symbol", "target", "name"],
    "glob": ["include", "file_glob", "files", "extension"],
    "k": ["limit", "top_k", "max_results", "count"],
    "limit": ["max", "count", "top_k", "k", "max_results"],
    "depth": ["levels", "max_depth"],
    "part": ["page", "chunk", "section"],
    "edits": ["changes", "patches", "replacements", "edit"],
    "title": ["description", "message", "summary", "name"],
}
SYMBOL_ARGS = {"symbol", "focus"}
PATH_KEYS = {"path", "paths", "file", "files", "test_file", "file_path", "filepath", "filename",
             "file_name", "relative_path", "directory", "folder", "dir"}
EXAMPLES = {
    "search_code": {"query": "compute mean of a list"},
    "read_symbol": {"symbol": "pkg/core.py::Calculator.total"},
    "read_file": {"path": "pkg/core.py", "start": 1, "end": 60},
    "grep": {"pattern": "def add", "glob": "*.py"},
    "find_callers": {"symbol": "pkg/core.py::add"},
    "find_callees": {"symbol": "pkg/core.py::Calculator.total"},
    "impact": {"symbol": "pkg/core.py::add"},
    "reach": {"symbol": "pkg/core.py::add"},
    "repo_map": {"budget": 1200},
    "list_symbols": {"path": "pkg/", "query": "total"},
    "list_dir": {"path": "pkg", "depth": 2},
    "find_files": {"pattern": "core"},
    "run_tests": {"paths": ["tests"], "k": "test_add"},
    "python_eval": {"code": "print(1 + 1)"},
    "shell": {"command": "git status", "where": "sandbox"},
    "edit": {"title": "fix add", "edits": [{"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a + b"}]},
    "write_file": {"path": "pkg/new.py", "content": "X = 1\n", "title": "add pkg/new.py"},
    "recall_step": {"n": 3, "part": 2},
    "ask_user": {"question": "Which module should own this?", "options": ["a", "b"]},
    "retrieve": {"symbols": ["pkg/core.py::add"], "queries": ["sum"], "expand": [{"symbol": "pkg/core.py::add", "rel": "callers"}]},
    "overview": {"question": "how does summing work?"},
    "remember": {"note": "legacy pkg/old.py must not be edited"},
    "recall": {"query": "legacy"},
    "git_log": {"path": "pkg/core.py", "n": 5},
    "spec_check": {},
    "tool_help": {"tool": "read_symbol"},
}
_EMPTY = re.compile(r"^(no matches|no files match|no valid symbols|\(no output\)|nothing retrieved|no [a-z]+ found|no matching notes|no history|\(empty\))", re.I)
_PITFALL_TIPS = (
    (r"no symbol matches|is a MODULE", "pass a symbol id such as pkg/core.py::name (copy it from search_code, list_symbols or repo_map), never an import path"),
    (r"missing required", "include every required argument shown in the signature"),
    (r"not a file inside|not a directory", "paths are relative to the repo root with forward slashes, e.g. pkg/core.py"),
    (r"search.*not found|closest text", "copy `search` EXACTLY from a read_symbol/read_file result (same indentation)"),
    (r"matches \d+ places", "add more surrounding lines so `search` is unique in the file"),
    (r"READ FIRST", "read the code (read_symbol / read_file) before editing it"),
    (r"bad regex", "pattern is a Python regex: escape ( ) [ ] . with a backslash"),
    (r"NOT RUN", "read the reason; use a read-only command or ask the user"),
)


def _sig(text: str) -> str:
    t = re.sub(r"0x[0-9a-f]+|\d+", "N", (text or "").strip().split("\n")[0])
    t = re.sub(r"['\"`][^'\"`]{18,}['\"`]", "'…'", t)
    t = re.sub(r"'[^']{1,60}'", "'_'", t)
    return t[:110]


def is_useful(ok: bool, output: str) -> bool:
    return bool(ok) and len(output.strip()) > 12 and not _EMPTY.match(output.strip())


class ToolBook:
    CAP_GOOD, CAP_BAD, CAP_ERR = 3, 3, 8

    def __init__(self, path=None):
        self.path = path
        d = read_json(path, {}) if path else {}
        self.stats: dict[str, dict] = d.get("tools", {}) if isinstance(d, dict) else {}
        self.ingested: list[str] = d.get("ingested", []) if isinstance(d, dict) else []
        self.dirty = False

    # ------------------------------------------------------------------ persistence
    def save(self):
        if self.path and self.dirty:
            write_json(self.path, {"version": 1, "updated": time.time(), "tools": self.stats, "ingested": self.ingested[-200:]})
            self.dirty = False

    def _t(self, tool: str) -> dict:
        return self.stats.setdefault(tool, {"calls": 0, "ok": 0, "useful": 0, "empty": 0, "errors": {}, "keys": {}, "good": [], "bad": [], "normalised": 0})

    # ------------------------------------------------------------------ normalise
    def normalize(self, tool: str, args, spec, root=None) -> tuple[dict, list[str]]:
        """-> (clean args, notes). `spec` is the registry Tool (None for unknown tools: returned untouched)."""
        if not isinstance(args, dict):
            raise ValueError("tool arguments must be an object")
        args = dict(args)
        notes: list[str] = []
        if spec is None:
            return args, notes
        valid = list(spec.params)
        for k in list(args):
            if k in spec.params:
                continue
            target = next((c for c, alts in ALIASES.items() if k in alts and c in spec.params and c not in args), None)
            if target is None and len(valid) == 1 and valid[0] not in args and isinstance(args[k], (str, int, list)) \
                    and spec.params[valid[0]][1]:
                target = valid[0]                       # one required parameter and one stray key: it can only mean that
            if target:
                args[target] = args.pop(k)
                notes.append(f"renamed argument `{k}` -> `{target}`")
                self._t(tool)["normalised"] += 1

        def clean_path(value):
            if not isinstance(value, str):
                raise ValueError("path arguments must contain only strings")
            raw = value.strip().strip("`'\"").replace("\\", "/")
            if not raw:
                raise ValueError("path arguments cannot be empty")
            if root is None:
                return raw[2:] if raw.startswith("./") else raw
            base = Path(root).resolve()
            candidate = Path(raw)
            if not candidate.is_absolute() and PureWindowsPath(value).is_absolute() and not Path(value).is_absolute():
                raise ValueError(f"path {value!r} is outside the workspace")
            try:
                resolved = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
                relative = resolved.relative_to(base)
            except (OSError, ValueError):
                raise ValueError(f"path {value!r} is outside the workspace") from None
            return relative.as_posix() or "."

        def normalize_value(key, value):
            if key in PATH_KEYS:
                if isinstance(value, str):
                    return clean_path(value)
                if isinstance(value, list):
                    if any(not isinstance(item, str) for item in value):
                        raise ValueError(f"`{key}` must contain only path strings")
                    return [clean_path(item) for item in value]
                raise ValueError(f"`{key}` must be a path string or array of paths")
            if isinstance(value, dict):
                return {k: normalize_value(k, v) for k, v in value.items()}
            if isinstance(value, list):
                return [normalize_value("", item) for item in value]
            if isinstance(value, str) and key in SYMBOL_ARGS:
                return value.strip().strip("`'\"").replace("()", "")
            return value

        for key, value in list(args.items()):
            cleaned = normalize_value(key, value)
            if cleaned != value:
                args[key] = cleaned
                notes.append(f"cleaned `{key}`: {value!r} -> {cleaned!r}")
        return args, notes

    # ------------------------------------------------------------------ learn
    def record(self, tool: str, args: dict, ok: bool, output: str, secs: float = 0.0) -> None:
        t = self._t(tool)
        t["calls"] += 1
        useful = is_useful(ok, output)
        t["ok"] += int(bool(ok))
        t["useful"] += int(useful)
        t["empty"] += int(bool(ok) and not useful)
        for k in (args or {}):
            ks = t["keys"].setdefault(k, {"n": 0, "ok": 0})
            ks["n"] += 1
            ks["ok"] += int(bool(ok))
        brief = {k: (v if not isinstance(v, str) else v[:120]) for k, v in list((args or {}).items())[:5]}
        if useful:
            if brief not in t["good"]:
                t["good"] = (t["good"] + [brief])[-self.CAP_GOOD:]
        elif not ok:
            sig = _sig(output)
            t["errors"][sig] = t["errors"].get(sig, 0) + 1
            if len(t["errors"]) > self.CAP_ERR * 3:
                t["errors"] = dict(sorted(t["errors"].items(), key=lambda kv: -kv[1])[: self.CAP_ERR * 2])
            t["bad"] = (t["bad"] + [{"args": brief, "error": sig}])[-self.CAP_BAD:]
        self.dirty = True
        if t["calls"] % 5 == 0 or not ok:
            self.save()

    def ingest_session(self, d: dict) -> int:
        """Replay a stored session's steps (bootstraps knowledge from every run before v0.4 existed)."""
        sid = str(d.get("id", ""))
        if not sid or sid in self.ingested:
            return 0
        n = 0
        for s in d.get("steps", []):
            if isinstance(s.get("args"), dict) and s.get("tool"):
                self.record(str(s["tool"]), s["args"], bool(s.get("ok")), str(s.get("obs", "")))
                n += 1
        self.ingested.append(sid)
        self.dirty = True
        self.save()
        return n

    # ------------------------------------------------------------------ teach
    def pitfalls(self, tool: str, min_count: int = 2) -> list[tuple[str, int, str]]:
        t = self.stats.get(tool, {})
        out = []
        for sig, n in sorted(t.get("errors", {}).items(), key=lambda kv: -kv[1]):
            if n >= min_count:
                tip = next((tip for rx, tip in _PITFALL_TIPS if re.search(rx, sig, re.I)), "")
                out.append((sig, n, tip))
        return out

    def rate(self, tool: str) -> float | None:
        t = self.stats.get(tool)
        return (t["useful"] / t["calls"]) if t and t["calls"] else None

    def example(self, tool: str) -> dict:
        t = self.stats.get(tool, {})
        return (t.get("good") or [EXAMPLES.get(tool, {})])[-1]

    def block(self, budget_chars: int = 900, tools=None) -> str:
        rows = []
        for tool, t in self.stats.items():
            if tools is not None and tool not in tools:
                continue
            pit = self.pitfalls(tool)
            if t["calls"] < 3 and not pit:
                continue
            score = (sum(n for _, n, _ in pit), t["calls"])
            line = f"- {tool}: {100 * t['useful'] // max(1, t['calls'])}% useful of {t['calls']} calls"
            if t.get("good"):
                import json
                line += f" · proven args {json.dumps(t['good'][-1], ensure_ascii=False)[:110]}"
            if pit:
                sig, n, tip = pit[0]
                line += f" · pitfall ({n}×): {sig[:60]}" + (f" → {tip}" if tip else "")
            rows.append((score, line))
        if not rows:
            return ""
        out, used = ["# TOOL PLAYBOOK (learned on this repo; follow it)"], 60
        for _, line in sorted(rows, reverse=True):
            if used + len(line) > budget_chars:
                break
            out.append(line)
            used += len(line) + 1
        return "\n".join(out) if len(out) > 1 else ""

    def help(self, tool, spec) -> str:
        import json
        lines = [spec.spec(), f"example: {json.dumps(EXAMPLES.get(tool, {}), ensure_ascii=False)}"]
        t = self.stats.get(tool)
        if t and t["calls"]:
            lines.append(f"learned here: {t['useful']}/{t['calls']} calls gave useful output; {t['empty']} empty; {t['calls'] - t['ok']} failed")
            if t["good"]:
                lines.append("arguments that worked: " + "; ".join(json.dumps(g, ensure_ascii=False)[:120] for g in t["good"]))
            for sig, n, tip in self.pitfalls(tool, 1)[:3]:
                lines.append(f"pitfall ({n}×) {sig[:90]}" + (f" → {tip}" if tip else ""))
            weak = [k for k, ks in t["keys"].items() if ks["n"] >= 3 and ks["ok"] / ks["n"] < 0.5]
            if weak:
                lines.append("arguments that mostly fail: " + ", ".join(weak))
        return "\n".join(lines)
