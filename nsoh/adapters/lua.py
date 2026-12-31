"""Lua language adapter using the shared NSOH adapter contract."""
from __future__ import annotations

import bisect
import re
import shutil
import subprocess
from pathlib import Path

from .base import AdapterResult, LanguageAdapter, SymbolMetadata


def _mask_lua(text: str) -> str:
    """Blank Lua comments and strings while preserving offsets and line numbers."""
    chars = list(text)
    n = len(text)
    i = 0

    def blank(start: int, end: int) -> None:
        for pos in range(start, min(end, n)):
            if chars[pos] != "\n":
                chars[pos] = " "

    while i < n:
        if text.startswith("--", i):
            match = re.match(r"--\[(=*)\[", text[i:])
            if match:
                close = "]" + match.group(1) + "]"
                end_at = text.find(close, i + match.end())
                end = n if end_at < 0 else end_at + len(close)
            else:
                end_at = text.find("\n", i)
                end = n if end_at < 0 else end_at
            blank(i, end)
            i = end
            continue
        if text[i] in {"'", '"'}:
            quote, start = text[i], i
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    i += 1
                    break
                i += 1
            blank(start, i)
            continue
        if text[i] == "[":
            match = re.match(r"\[(=*)\[", text[i:])
            if match:
                close = "]" + match.group(1) + "]"
                end_at = text.find(close, i + match.end())
                end = n if end_at < 0 else end_at + len(close)
                blank(i, end)
                i = end
                continue
        i += 1
    return "".join(chars)


class LuaAdapter(LanguageAdapter):
    """Lua source parser, diagnostics and execution adapter."""

    language = "lua"
    extensions = (".lua",)

    _FUNCTIONS = (
        re.compile(
            r"(?m)^[ \t]*(?:local[ \t]+)?function[ \t]+"
            r"(?P<name>[A-Za-z_]\w*(?:[.:][A-Za-z_]\w*)*)[ \t]*\("
        ),
        re.compile(
            r"(?m)^[ \t]*local[ \t]+(?P<name>[A-Za-z_]\w*)[ \t]*="
            r"[ \t]*function[ \t]*\("
        ),
        re.compile(
            r"(?m)^[ \t]*(?P<name>[A-Za-z_]\w*(?:[.:][A-Za-z_]\w*)*)[ \t]*="
            r"[ \t]*function[ \t]*\("
        ),
    )

    def capabilities(self) -> dict[str, bool]:
        runtime = bool(shutil.which("lua") or shutil.which("luajit"))
        compiler = bool(shutil.which("luac"))
        return {"parse": True, "symbols": True, "diagnostics": compiler,
                "format": bool(shutil.which("stylua")), "execute": runtime,
                "edit": False, "notebook": False}

    def parse(self, path: Path, text: str) -> AdapterResult:
        masked = _mask_lua(text)
        line_starts = [0]
        line_starts.extend(match.end() for match in re.finditer("\n", text))

        def line_at(offset: int) -> int:
            return bisect.bisect_right(line_starts, offset)

        def function_end(function_offset: int, fallback_line: int) -> tuple[int, bool]:
            depth = 0
            tokens = re.finditer(r"\b(function|if|do|repeat|end|until)\b", masked[function_offset:])
            for token in tokens:
                word = token.group(1)
                if word in {"function", "if", "do", "repeat"}:
                    depth += 1
                else:
                    depth -= 1
                    if depth == 0:
                        return line_at(function_offset + token.end() - 1), True
            return fallback_line, False

        symbols: list[SymbolMetadata] = []
        seen: set[tuple[str, int]] = set()
        for pattern in self._FUNCTIONS:
            for match in pattern.finditer(masked):
                raw_name = match.group("name")
                name = raw_name.rsplit(".", 1)[-1].rsplit(":", 1)[-1]
                line = line_at(match.start("name"))
                key = (raw_name, line)
                if key in seen:
                    continue
                seen.add(key)
                parent = raw_name.rsplit(".", 1)[0] if "." in raw_name else (
                    raw_name.rsplit(":", 1)[0] if ":" in raw_name else None
                )
                function_match = re.search(r"\bfunction\b", masked[match.start():match.end()])
                function_offset = match.start() + function_match.start() if function_match else match.start()
                end_line, end_known = function_end(function_offset, line)
                symbols.append(SymbolMetadata(
                    name, "method" if parent else "function", str(path), line, end_line,
                    parent=parent,
                    metadata={"qualified_name": raw_name, "end_known": end_known, "language": "lua"},
                ))

        table_pattern = re.compile(
            r"(?m)^[ \t]*(?:local[ \t]+)?(?P<name>[A-Za-z_]\w*)[ \t]*=[ \t]*\{"
        )
        for match in table_pattern.finditer(masked):
            name = match.group("name")
            line = line_at(match.start("name"))
            if (name, line) not in seen:
                symbols.append(SymbolMetadata(
                    name, "table", str(path), line, line,
                    metadata={"qualified_name": name, "end_known": False, "language": "lua"},
                ))

        imports = []
        for match in re.finditer(r"\brequire\b", masked):
            # Strings are blanked in `masked`, so never let a whitespace matcher
            # consume the blanked module name. Walk the original source instead.
            pos = match.end()
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if pos < len(text) and text[pos] == "(":
                pos += 1
                while pos < len(text) and text[pos].isspace():
                    pos += 1
            if pos >= len(text) or text[pos] not in {"'", '"'}:
                continue
            quote = text[pos]
            end = pos + 1
            value = []
            while end < len(text):
                if text[end] == "\\\\" and end + 1 < len(text):
                    value.append(text[end + 1])
                    end += 2
                    continue
                if text[end] == quote:
                    break
                value.append(text[end])
                end += 1
            if end < len(text):
                module = "".join(value).strip()
                if module and module not in imports:
                    imports.append(module)

        symbols.sort(key=lambda item: (item.lineno, item.kind, item.name))
        return AdapterResult(True, symbols=symbols,
                             data={"imports": imports, "import_confidence": "lexical"})

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        compiler = shutil.which("luac")
        if not compiler:
            return AdapterResult(False, "NOT RUN - luac is unavailable", unsupported=["diagnostics"],
                                 diagnostics=["Install luac to enable Lua syntax verification"])
        try:
            proc = subprocess.run([compiler, "-p", "-"], input=text.encode("utf-8"),
                                  capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AdapterResult(False, diagnostics=[f"Lua syntax check failed: {exc}"])
        output = (proc.stdout + proc.stderr).decode("utf-8", errors="replace").strip()
        return AdapterResult(proc.returncode == 0, output,
                             diagnostics=[] if proc.returncode == 0 else [output or "luac rejected source"])

    def format(self, path: Path, text: str) -> AdapterResult:
        formatter = shutil.which("stylua")
        if not formatter:
            return self.unsupported("format")
        try:
            proc = subprocess.run(
                [formatter, "--search-parent-directories", "--stdin-filepath", str(path), "-"],
                input=text.encode("utf-8"), capture_output=True, timeout=30, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AdapterResult(False, diagnostics=[f"StyLua failed: {exc}"])
        output = proc.stdout.decode("utf-8", errors="replace")
        errors = proc.stderr.decode("utf-8", errors="replace").strip()
        return AdapterResult(proc.returncode == 0, output,
                             diagnostics=[] if proc.returncode == 0 else [errors or "StyLua failed"])

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        runtime = shutil.which("lua") or shutil.which("luajit")
        if not runtime:
            return AdapterResult(False, "NOT RUN - Lua runtime is unavailable",
                                 diagnostics=["lua or luajit executable not found"])
        try:
            proc = subprocess.run([runtime, str(path)], cwd=str(cwd), capture_output=True,
                                  timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - Lua execution timed out", diagnostics=["timeout"])
        except OSError as exc:
            return AdapterResult(False, diagnostics=[f"cannot execute Lua: {exc}"])
        output = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")[:20000]
        return AdapterResult(proc.returncode == 0, output,
                             diagnostics=[] if proc.returncode == 0 else [f"exit {proc.returncode}"])
