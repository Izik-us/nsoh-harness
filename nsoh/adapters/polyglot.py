"""Deterministic lightweight adapters for JavaScript, TypeScript, C/C++, and MATLAB/Octave."""
from __future__ import annotations

import bisect
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..utilities.textio import decode_bytes
from .base import AdapterResult, LanguageAdapter, SymbolMetadata


def _decode_output(data) -> str:
    """Decode subprocess output with the universal decoder, never with the locale."""
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    return decode_bytes(bytes(data))[0]


def _run(args, *, input_text: str | None = None, **kwargs):
    """subprocess.run capturing bytes; stdout/stderr come back decoded without the locale."""
    kwargs.pop("text", None)
    kwargs.setdefault("capture_output", True)
    if input_text is not None:
        kwargs["input"] = input_text.encode("utf-8")
    proc = subprocess.run(args, **kwargs)
    return SimpleNamespace(returncode=proc.returncode,
                           stdout=_decode_output(getattr(proc, "stdout", None)),
                           stderr=_decode_output(getattr(proc, "stderr", None)))


class _LineIndex:
    """Line-start offsets computed once; offsets map to 1-based lines by binary search."""

    def __init__(self, text: str):
        self.starts = [0] + [match.end() for match in re.finditer("\n", text)]

    def line(self, offset: int) -> int:
        return bisect.bisect_right(self.starts, offset)


def _ancestors_within_project(path: Path):
    """Yield the file's directory and its parents, stopping at the repository root (.git)."""
    directory = Path(os.path.abspath(path)).parent
    for current in (directory, *directory.parents):
        yield current
        if (current / ".git").exists():
            return


def _find_project_file(path: Path, names: tuple[str, ...]) -> Path | None:
    for directory in _ancestors_within_project(path):
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return candidate
    return None


def _same_path(left, right) -> bool:
    return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(os.path.abspath(str(right)))


_C_SOURCE_SUFFIXES = {".c"}
_CPP_SOURCE_SUFFIXES = {".cpp", ".cc", ".cxx", ".c++", ".hpp", ".hh", ".hxx", ".h++"}


def _compile_database_entry(path: Path):
    """Return (entry, exact) from a compile_commands.json for path, or (None, False).

    A header has no entry of its own, so the entry of a source file in the same
    directory (else any entry) supplies its flags; exact is False in that case.
    """
    database = _find_project_file(path, ("compile_commands.json", "build/compile_commands.json"))
    if database is None:
        return None, False
    try:
        entries = json.loads(decode_bytes(database.read_bytes())[0])
    except (OSError, ValueError):
        return None, False
    if not isinstance(entries, list):
        return None, False
    neighbour = fallback = None
    for entry in entries:
        if not isinstance(entry, dict) or "file" not in entry:
            continue
        directory = Path(entry.get("directory") or database.parent)
        source = Path(entry["file"])
        source = source if source.is_absolute() else directory / source
        entry = dict(entry, directory=str(directory), file=str(source))
        if _same_path(source, path):
            return entry, True
        if neighbour is None and _same_path(source.parent, Path(path).parent):
            neighbour = entry
        fallback = fallback or entry
    entry = neighbour or fallback
    return entry, False


def _database_arguments(entry: dict) -> list[str]:
    """The entry's compiler invocation with outputs, the source and build-only flags removed."""
    arguments = entry.get("arguments")
    if not arguments:
        arguments = shlex.split(entry.get("command", ""), posix=os.name != "nt")
    arguments = [str(argument) for argument in arguments]
    if not arguments:
        return []
    directory = entry["directory"]
    out = [arguments[0]]
    index = 1
    while index < len(arguments):
        argument = arguments[index]
        if argument in {"-o", "-MF", "-MT", "-MQ"}:
            index += 2
            continue
        if argument in {"-c", "-S", "-E", "-M", "-MM", "-MD", "-MMD", "-MP", "-fsyntax-only"} or (
                argument.startswith("-o") and len(argument) > 2):
            index += 1
            continue
        if not argument.startswith("-") and _same_path(Path(directory) / argument, entry["file"]):
            index += 1
            continue
        out.append(argument)
        index += 1
    return out


def _header_is_cpp(path: Path, text: str, entry: dict | None) -> bool:
    """Decide the language of a generic header from project information, neighbours or content."""
    if entry is not None:
        return Path(entry["file"]).suffix.lower() in _CPP_SOURCE_SUFFIXES
    if re.search(r"(?m)^\s*(?:class|namespace|template\s*<)|\bstd::|extern\s+\"C\"\s*\{?\s*$", text) \
            and not re.search(r"#\s*ifdef\s+__cplusplus", text):
        return True
    c_count = cpp_count = 0
    parent = Path(path).parent
    for directory in (parent, parent.parent):
        try:
            for item in directory.iterdir():
                suffix = item.suffix.lower()
                c_count += suffix in _C_SOURCE_SUFFIXES
                cpp_count += suffix in _CPP_SOURCE_SUFFIXES
        except OSError:
            continue
        if c_count or cpp_count:
            break
    return cpp_count > c_count


def detect_c_family_header(path: Path) -> str:
    """Classify a generic .h file as C or C++ using project/neighbor evidence."""
    path = Path(path)
    try:
        text = decode_bytes(path.read_bytes())[0]
    except OSError:
        return "c"
    entry, _exact = _compile_database_entry(path)
    return "cpp" if _header_is_cpp(path, text, entry) else "c"


_GCC_DIAGNOSTIC = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?:(?P<col>\d+):)?\s*(?P<severity>fatal error|error):\s*(?P<message>.*)$")
_TSC_DIAGNOSTIC = re.compile(r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s*error\s+(?P<message>.*)$")


def _errors_in_candidate(output: str, candidate: Path, pattern) -> list[str]:
    errors = []
    for line in output.splitlines():
        match = pattern.match(line.strip())
        if match and Path(match.group("file").strip()).name == candidate.name:
            errors.append(line.strip())
    return errors


def _compiler_verdict(proc, candidate: Path, original: Path, pattern, best_effort: bool,
                      tool: str) -> AdapterResult:
    """Fail only on errors located in the edited file; other failures are advisory."""
    output = ((proc.stdout or "") + (proc.stderr or "")).replace(str(candidate), str(original))
    output = output.replace(candidate.name, original.name).strip()
    raw = (proc.stdout or "") + (proc.stderr or "")
    errors = [error.replace(str(candidate), str(original)).replace(candidate.name, original.name)
              for error in _errors_in_candidate(raw, candidate, pattern)]
    if errors:
        return AdapterResult(False, output, diagnostics=errors, best_effort=best_effort)
    if proc.returncode != 0:
        return AdapterResult(False, output, best_effort=True, diagnostics=[
            f"{tool} exited {proc.returncode} without errors located in {original.name}: "
            + (output[:2000] or "no output")])
    return AdapterResult(True, output, best_effort=best_effort)


@contextmanager
def _candidate_source(path: Path, text: str, suffix: str | None = None):
    """Write proposed source beside the original so relative imports/includes resolve normally."""
    candidate = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=suffix or Path(path).suffix,
            prefix=".nsoh-check-", dir=str(Path(path).parent), delete=False,
        ) as handle:
            handle.write(text)
            candidate = Path(handle.name)
        yield candidate
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)



@contextmanager
def _candidate_jsx_types(path: Path):
    """Provide fallback intrinsic JSX tags for syntax diagnostics without React typings."""
    candidate = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".d.ts",
            prefix=".nsoh-jsx-types-", dir=str(Path(path).parent), delete=False,
        ) as handle:
            handle.write(
                "declare namespace JSX { interface IntrinsicElements "
                "{ [elementName: string]: any; } }\n"
            )
            candidate = Path(handle.name)
        yield candidate
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)


class RegexAdapter(LanguageAdapter):
    def _symbols(self, path: Path, text: str, patterns: tuple[tuple[str, str, str], ...]) -> list[SymbolMetadata]:
        lines = _LineIndex(text)
        out = []
        for pattern, kind, name_group in patterns:
            for match in re.finditer(pattern, text, re.M):
                name = match.group(name_group)
                line = lines.line(match.start(name_group))
                out.append(SymbolMetadata(name, kind, str(path), line, line, metadata={"end_known": False}))
        return out


_C_FUNCTION_NAME = re.compile(
    r"(?P<name>(?:[A-Za-z_]\w*::)*(?:~?[A-Za-z_]\w*))\s*\("
)
_C_CONTROL_WORDS = {
    "if", "for", "while", "switch", "catch", "else", "do", "try",
    "sizeof", "alignof", "decltype", "noexcept", "static_assert",
    "return", "throw", "new", "delete", "co_return", "co_await",
    "case", "default", "typeid", "requires",
}
_C_ATTRIBUTE_WORDS = {"__attribute__", "__declspec", "alignas", "_Alignas", "__asm__", "asm", "__asm",
                      "_Pragma", "__pragma"}
_C_RAW_STRING_PREFIX = re.compile(r"(?:u8|[uUL])?R")
_C_ACCEPTED_SUFFIX = re.compile(
    r"^(?:(?:const|volatile|noexcept|override|final|try|throw|requires)\b|&&?|->|__attribute__|__declspec|\[\[)")


def _mask_c_family_comments_and_strings(text: str) -> str:
    """Blank comments, quoted literals and preprocessor lines while preserving offsets and line numbers.

    Digit separators (1'000) are not character literals, raw strings (R"x(...)x") end at their
    own delimiter, and ordinary literals stop at an unescaped newline so one stray quote cannot
    hide the rest of the file.
    """
    chars = list(text)
    length = len(text)

    def blank(start: int, end: int) -> None:
        for pos in range(start, min(end, length)):
            if chars[pos] != "\n":
                chars[pos] = " "

    i = 0
    at_line_start = True
    while i < length:
        char = text[i]
        if char == "\n":
            at_line_start = True
            i += 1
            continue
        if char in " \t\r\f\v":
            i += 1
            continue
        if char == "#" and at_line_start:
            end = i
            while True:
                newline = text.find("\n", end)
                if newline < 0:
                    end = length
                    break
                if text[end:newline].rstrip("\r").endswith("\\"):
                    end = newline + 1
                    continue
                end = newline
                break
            blank(i, end)
            i = end
            continue
        at_line_start = False
        if text.startswith("//", i):
            end = text.find("\n", i)
            end = length if end < 0 else end
            blank(i, end)
            i = end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = length if end < 0 else end + 2
            blank(i, end)
            i = end
            continue
        if char in {"'", '"'}:
            token_start = i
            while token_start > 0 and (text[token_start - 1].isalnum() or text[token_start - 1] in "_'."):
                token_start -= 1
            token = text[token_start:i]
            if char == "'" and token[:1].isdigit():
                i += 1                                   # digit separator: 1'000'000, 0xFF'FF
                continue
            if char == '"' and _C_RAW_STRING_PREFIX.fullmatch(token):
                opening = text.find("(", i + 1, i + 18)
                delimiter = text[i + 1:opening] if opening >= 0 else None
                if delimiter is not None and not re.search(r"[\s\\()]", delimiter):
                    closing = text.find(")" + delimiter + '"', opening + 1)
                    end = length if closing < 0 else closing + len(delimiter) + 2
                    blank(i, end)
                    i = end
                    continue
            quote = char
            start = i
            i += 1
            while i < length:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    i += 1
                    break
                if text[i] == "\n":
                    break
                i += 1
            blank(start, i)
            continue
        i += 1
    return "".join(chars)


def _brace_pairs(masked: str) -> dict[int, int]:
    stack = []
    pairs = {}
    for index, char in enumerate(masked):
        if char == "{":
            stack.append(index)
        elif char == "}" and stack:
            pairs[stack.pop()] = index
    return pairs


def _matching_paren(text: str, opening: int) -> int | None:
    depth = 0
    for index in range(opening, len(text)):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _declared_c_family_function(header: str, cpp: bool) -> str | None:
    """Recognize the first declarator before a block, excluding control statements.

    The first name followed by a parameter list whose suffix may precede a body decides the
    result, so names inside a constructor initialiser list or an attribute are never chosen.
    """
    lines = [line for line in header.splitlines() if not line.lstrip().startswith("#")]
    candidate = "\n".join(lines).strip()
    if not candidate:
        return None

    position = 0
    while True:
        match = _C_FUNCTION_NAME.search(candidate, position)
        if match is None:
            return None
        qualified_name = match.group("name")
        simple_name = qualified_name.rsplit("::", 1)[-1]
        opening = candidate.find("(", match.end("name"))
        closing = _matching_paren(candidate, opening)
        if closing is None:
            return None
        if simple_name in _C_ATTRIBUTE_WORDS:
            position = closing + 1
            continue
        if simple_name in _C_CONTROL_WORDS:
            position = match.end()
            continue
        suffix = candidate[closing + 1:].strip()
        initialiser_list = cpp and suffix.startswith(":") and not suffix.startswith("::")
        if suffix and not initialiser_list and not _C_ACCEPTED_SUFFIX.match(suffix):
            position = match.end()
            continue

        prefix = candidate[:match.start("name")].strip()
        template_prefix = re.sub(r"\btemplate\s*<[^>]*>", "", prefix, flags=re.S)
        if re.search(r"\b(?:return|throw|co_return|new|delete)\b", template_prefix):
            return None
        if "=" in template_prefix:
            return None
        if not prefix:
            parts = qualified_name.split("::")
            constructor = len(parts) >= 2 and parts[-1].lstrip("~") == parts[-2]
            if not cpp or not (constructor or initialiser_list):
                return None
        elif not re.search(r"[A-Za-z_]\w*", template_prefix):
            return None
        return simple_name


def _c_family_function_symbols(path: Path, text: str, cpp: bool = False,
                               masked: str | None = None) -> list[SymbolMetadata]:
    """Extract function definitions with complete brace-delimited source ranges.

    This is a lightweight structural parser, not a replacement for Clang/tree-sitter.
    """
    masked = _mask_c_family_comments_and_strings(text) if masked is None else masked
    pairs = _brace_pairs(masked)
    lines = _LineIndex(text)
    symbols = []
    boundary = 0
    paren_depth = 0
    bracket_depth = 0

    for index, char in enumerate(masked):
        if char == "(":
            paren_depth += 1
        elif char == ")":
            paren_depth = max(0, paren_depth - 1)
        elif char == "[":
            bracket_depth += 1
        elif char == "]":
            bracket_depth = max(0, bracket_depth - 1)
        elif char == "{" and paren_depth == 0 and bracket_depth == 0:
            header = masked[boundary:index]
            name = _declared_c_family_function(header, cpp)
            closing = pairs.get(index)
            if name and closing is not None:
                declaration_offset = 0
                for line in header.splitlines(keepends=True):
                    if line.lstrip().startswith("#"):
                        declaration_offset += len(line)
                        continue
                    if line.strip():
                        declaration_offset += len(line) - len(line.lstrip())
                        break
                    declaration_offset += len(line)
                start_offset = boundary + declaration_offset
                start_line = lines.line(start_offset)
                end_line = lines.line(closing)
                symbols.append(SymbolMetadata(
                    name, "method" if cpp else "function", str(path),
                    start_line, end_line,
                ))
            boundary = index + 1
        elif char == "}" and paren_depth == 0 and bracket_depth == 0:
            boundary = index + 1
        elif char == ":" and paren_depth == 0 and bracket_depth == 0:
            label = masked[boundary:index].strip()
            if label in {"public", "private", "protected"}:
                boundary = index + 1
        elif char == ";" and paren_depth == 0 and bracket_depth == 0:
            boundary = index + 1

    return symbols


def _matlab_string_literal(value: str) -> str:
    """Return a MATLAB character-vector literal with embedded quotes doubled."""
    return "'" + value.replace("'", "''") + "'"


def _contains_jsx(text: str) -> bool:
    """Conservatively detect JSX element or fragment syntax."""
    return bool(re.search(r"</?[A-Za-z][\w:.-]*(?:\s|/?>)|<>|</>", text))


def _mask_js_comments_and_strings(text: str) -> str:
    """Blank JavaScript/TypeScript comments and string/template literals, preserving offsets.

    Quoted strings stop at an unescaped newline (they cannot span lines), so a stray quote,
    for example inside a regular-expression literal, cannot hide the rest of the file.
    """
    chars = list(text)
    length = len(text)

    def blank(start: int, end: int) -> None:
        for pos in range(start, min(end, length)):
            if chars[pos] != "\n":
                chars[pos] = " "

    i = 0
    while i < length:
        char = text[i]
        if text.startswith("//", i):
            end = text.find("\n", i)
            end = length if end < 0 else end
            blank(i, end)
            i = end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = length if end < 0 else end + 2
            blank(i, end)
            i = end
            continue
        if char in {"'", '"', "`"}:
            start = i
            i += 1
            while i < length:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == char:
                    i += 1
                    break
                if text[i] == "\n" and char != "`":
                    break
                i += 1
            blank(start, i)
            continue
        i += 1
    return "".join(chars)


_JS_IDENT = r"[A-Za-z_$][\w$]*"
_JS_PARAMS = r"\((?:[^()]|\([^()]*\))*\)"
_JS_ARROW_HEAD = (r"(?:async\s+)?(?:<[^<>;{}()]*>\s*)?(?:" + _JS_PARAMS + r"|" + _JS_IDENT + r")"
                  r"(?:[ \t]*:[ \t]*[^=;{}\n]+?)?\s*=>")
_JS_FUNCTION = re.compile(
    r"(?<![\w$.])(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:async\s+)?function\b\s*(?P<star>\*)?\s*"
    r"(?P<name>" + _JS_IDENT + r")")
_JS_CLASS = re.compile(
    r"(?<![\w$.])(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?class\s+(?P<name>" + _JS_IDENT + r")")
_JS_VARIABLE_FUNCTION = re.compile(
    r"(?<![\w$.])(?:export\s+)?(?:const|let|var)\s+(?P<name>" + _JS_IDENT + r")\s*(?::[^=;\n]*)?=\s*"
    r"(?:(?P<arrow>" + _JS_ARROW_HEAD + r")|(?:async\s+)?function\b\s*(?P<star>\*)?)")
_JS_MODIFIERS = r"(?:(?:public|private|protected|static|async|readonly|override|abstract|declare|get|set|accessor)[ \t]+)*"
_JS_METHOD = re.compile(
    r"(?m)(?:^|(?<=[{;}]))[ \t]*" + _JS_MODIFIERS + r"(?P<star>\*[ \t]*)?(?P<name>#?" + _JS_IDENT + r")"
    r"[ \t]*\??[ \t]*(?:<[^<>;{}\n]*>[ \t]*)?" + _JS_PARAMS + r"\s*(?::[^{};=]*)?\{")
_JS_FIELD_ARROW = re.compile(
    r"(?m)(?:^|(?<=[{;}]))[ \t]*(?:(?:public|private|protected|static|readonly|override)[ \t]+)*"
    r"(?P<name>#?" + _JS_IDENT + r")[ \t]*[?!]?[ \t]*(?::[^=;\n]*)?=[ \t]*(?P<arrow>" + _JS_ARROW_HEAD + r")")
_TS_INTERFACE = re.compile(
    r"(?<![\w$.])(?:export\s+)?(?:declare\s+)?interface\s+(?P<name>" + _JS_IDENT + r")")
_TS_TYPE = re.compile(
    r"(?<![\w$.])(?:export\s+)?(?:declare\s+)?type\s+(?P<name>" + _JS_IDENT + r")\s*(?:<[^;]*?>\s*)?=")
_JS_NOT_METHODS = {"if", "for", "while", "switch", "catch", "with", "return", "function", "do", "else"}
_JS_BEFORE_PARAMS = re.compile(r"\s*(?:\*\s*)?(?:[A-Za-z_$][\w$]*\s*)?(?:<[^(){};]*>\s*)?\(")
_JS_BODY_AFTER_PARAMS = re.compile(r"\s*(?::[^{};=]*)?\{")
_JS_BODY_AFTER_HEADER = re.compile(r"[^{};]*\{")
_JS_BODY_AFTER_ARROW = re.compile(r"\s*\{")


class _JsScanner:
    """Symbol extraction over masked JavaScript/TypeScript text with brace-derived end lines."""

    def __init__(self, path: Path, text: str):
        self.path = str(path)
        self.masked = _mask_js_comments_and_strings(text)
        self.lines = _LineIndex(text)
        self.pairs = _brace_pairs(self.masked)
        self.brace_positions = []
        self.brace_depths = []
        depth = 0
        for index, char in enumerate(self.masked):
            if char == "{":
                depth += 1
            elif char == "}":
                depth = max(0, depth - 1)
            else:
                continue
            self.brace_positions.append(index)
            self.brace_depths.append(depth)

    def depth_at(self, offset: int) -> int:
        position = bisect.bisect_left(self.brace_positions, offset)
        return self.brace_depths[position - 1] if position else 0

    def body_after_params(self, offset: int) -> int | None:
        before = _JS_BEFORE_PARAMS.match(self.masked, offset)
        if before is None:
            return None
        closing = _matching_paren(self.masked, before.end() - 1)
        if closing is None:
            return None
        match = _JS_BODY_AFTER_PARAMS.match(self.masked, closing + 1)
        return match.end() - 1 if match else None

    def symbol(self, name: str, kind: str, start: int, brace: int | None,
               parent: str | None = None, **metadata) -> SymbolMetadata:
        line = self.lines.line(start)
        closing = self.pairs.get(brace) if brace is not None else None
        if closing is None:
            metadata["end_known"] = False
            end_line = line
        else:
            end_line = self.lines.line(closing)
        return SymbolMetadata(name, kind, self.path, line, end_line, parent, metadata)

    def scan(self, typescript: bool = False) -> list[SymbolMetadata]:
        masked = self.masked
        out = []
        for match in _JS_FUNCTION.finditer(masked):
            extra: dict[str, Any] = {"generator": True} if match.group("star") else {}
            out.append(self.symbol(match.group("name"), "function", match.start(),
                                   self.body_after_params(match.end()), **extra))
        for match in _JS_VARIABLE_FUNCTION.finditer(masked):
            if match.group("arrow"):
                body = _JS_BODY_AFTER_ARROW.match(masked, match.end())
                brace = body.end() - 1 if body else None
            else:
                brace = self.body_after_params(match.end())
            extra: dict[str, Any] = {"generator": True} if match.group("star") else {}
            out.append(self.symbol(match.group("name"), "function", match.start(), brace, **extra))
        for match in _JS_CLASS.finditer(masked):
            header = _JS_BODY_AFTER_HEADER.match(masked, match.end())
            brace = header.end() - 1 if header else None
            out.append(self.symbol(match.group("name"), "class", match.start(), brace))
            closing = self.pairs.get(brace) if brace is not None else None
            if brace is not None and closing is not None:
                out.extend(self.methods(match.group("name"), brace, closing))
        if typescript:
            for match in _TS_INTERFACE.finditer(masked):
                header = _JS_BODY_AFTER_HEADER.match(masked, match.end())
                out.append(self.symbol(match.group("name"), "interface", match.start(),
                                       header.end() - 1 if header else None))
            for match in _TS_TYPE.finditer(masked):
                out.append(self.symbol(match.group("name"), "type", match.start(), None))
        out.sort(key=lambda symbol: (symbol.lineno, symbol.end_lineno, symbol.kind, symbol.name))
        return out

    def methods(self, owner: str, opening: int, closing: int) -> list[SymbolMetadata]:
        member_depth = self.depth_at(opening) + 1
        found = {}
        for match in _JS_METHOD.finditer(self.masked, opening + 1, closing):
            name = match.group("name")
            if name in _JS_NOT_METHODS or self.depth_at(match.start("name")) != member_depth:
                continue
            extra: dict[str, Any] = {"generator": True} if match.group("star") else {}
            found[match.start("name")] = self.symbol(name, "method", match.start("name"),
                                                     match.end() - 1, owner, **extra)
        for match in _JS_FIELD_ARROW.finditer(self.masked, opening + 1, closing):
            name = match.group("name")
            if name in _JS_NOT_METHODS or self.depth_at(match.start("name")) != member_depth:
                continue
            body = _JS_BODY_AFTER_ARROW.match(self.masked, match.end())
            found.setdefault(match.start("name"), self.symbol(
                name, "method", match.start("name"), body.end() - 1 if body else None, owner))
        return list(found.values())


class JavaScriptAdapter(RegexAdapter):
    language = "javascript"
    extensions = (".js", ".jsx", ".mjs", ".cjs")

    def capabilities(self) -> dict[str, bool]:
        return {"parse": True, "symbols": True, "diagnostics": bool(shutil.which("node") or shutil.which("tsc")),
                "format": False, "execute": bool(shutil.which("node")), "edit": False, "notebook": False}

    def parse(self, path: Path, text: str) -> AdapterResult:
        return AdapterResult(True, symbols=_JsScanner(path, text).scan(typescript=False))

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        node = shutil.which("node")
        tsc = shutil.which("tsc")
        if not node and not (path.suffix.lower() == ".jsx" and tsc):
            return AdapterResult(False, unsupported=["diagnostics"],
                                 diagnostics=["NOT RUN - Node.js/TypeScript diagnostics are unavailable"])

        # Node does not recognize .jsx as a module extension or parse JSX grammar.
        contains_jsx = path.suffix.lower() == ".jsx" and _contains_jsx(text)
        use_tsc = path.suffix.lower() == ".jsx" and bool(tsc) and (contains_jsx or not node)
        if contains_jsx and not tsc:
            return AdapterResult(
                False, "NOT RUN - JSX syntax diagnostics require the TypeScript compiler",
                unsupported=["diagnostics"],
                diagnostics=["Node.js does not parse JSX; install tsc to validate JSX source"],
            )
        if not node and not use_tsc:
            return AdapterResult(False, unsupported=["diagnostics"],
                                 diagnostics=["NOT RUN - Node.js is unavailable"])

        try:
            if use_tsc:
                with _candidate_source(path, text, suffix=".jsx") as candidate:
                    with _candidate_jsx_types(path) as jsx_types:
                        proc = _run(
                            [tsc, "--pretty", "false", "--noEmit", "--allowJs",
                             "--jsx", "preserve", "--skipLibCheck",
                             str(candidate), str(jsx_types)],
                            timeout=60, check=False,
                        )
            else:
                suffix = Path(path).suffix
                if suffix.lower() == ".jsx":
                    suffix = ".mjs" if re.search(r"(?m)^\s*(?:import|export)\b", text) else ".js"
                with _candidate_source(path, text, suffix=suffix) as candidate:
                    proc = _run([node, "--check", str(candidate)], timeout=30, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - JavaScript diagnostics timed out", diagnostics=["timeout"])
        except OSError as exc:
            return AdapterResult(False, diagnostics=[f"cannot run JavaScript diagnostics: {exc}"])
        output = (proc.stdout or "") + (proc.stderr or "")
        return AdapterResult(proc.returncode == 0, output.strip(),
                             diagnostics=[] if proc.returncode == 0 else [output.strip() or f"compiler exited {proc.returncode}"])

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        node = shutil.which("node")
        if not node:
            return AdapterResult(False, "NOT RUN - Node.js is unavailable",
                                 diagnostics=["Node.js executable not found"])
        try:
            proc = _run([node, str(path)], cwd=str(cwd), timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        return AdapterResult(proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or ""))[:20000],
                             diagnostics=[] if proc.returncode == 0 else [f"exit {proc.returncode}"])


@contextmanager
def _candidate_tsconfig(config: Path, candidate: Path):
    """A temporary project beside tsconfig.json that checks only the candidate with the project's options."""
    project = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json",
            prefix=".nsoh-tsconfig-", dir=str(config.parent), delete=False,
        ) as handle:
            json.dump({
                "extends": "./" + config.name,
                "compilerOptions": {"noEmit": True, "incremental": False, "composite": False},
                "files": [str(candidate)],
                "include": [],
            }, handle)
            project = Path(handle.name)
        yield project
    finally:
        if project is not None:
            project.unlink(missing_ok=True)


class TypeScriptAdapter(JavaScriptAdapter):
    language = "typescript"
    extensions = (".ts", ".tsx")

    def capabilities(self) -> dict[str, bool]:
        return {"parse": True, "symbols": True, "diagnostics": bool(shutil.which("tsc")),
                "format": False, "execute": bool(shutil.which("tsx") or shutil.which("ts-node")),
                "edit": False, "notebook": False}

    def parse(self, path: Path, text: str) -> AdapterResult:
        return AdapterResult(True, symbols=_JsScanner(path, text).scan(typescript=True))

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        """Check the proposed text against the project's tsconfig.json when there is one.

        Without a project configuration the single-file check is best-effort (non-blocking);
        either way only errors located in the edited file fail the check.
        """
        tsc = shutil.which("tsc")
        if not tsc:
            return AdapterResult(False, "NOT RUN - TypeScript compiler is unavailable",
                                 unsupported=["diagnostics"], diagnostics=["tsc executable not found"])
        config = _find_project_file(path, ("tsconfig.json",))
        try:
            with _candidate_source(path, text) as candidate:
                if config is not None:
                    with _candidate_tsconfig(config, candidate) as project:
                        proc = _run([tsc, "--pretty", "false", "-p", str(project)],
                                    cwd=str(config.parent), timeout=120, check=False)
                else:
                    args = [tsc, "--pretty", "false", "--noEmit"]
                    if path.suffix.lower() == ".tsx":
                        args.extend(["--jsx", "preserve"])
                        with _candidate_jsx_types(path) as jsx_types:
                            args.extend([str(candidate), str(jsx_types)])
                            proc = _run(args, timeout=60, check=False)
                    else:
                        args.append(str(candidate))
                        proc = _run(args, timeout=60, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - TypeScript diagnostics timed out", diagnostics=["timeout"])
        except OSError as exc:
            return AdapterResult(False, diagnostics=[f"cannot run TypeScript diagnostics: {exc}"])
        return _compiler_verdict(proc, candidate, Path(path), _TSC_DIAGNOSTIC,
                                 best_effort=config is None, tool="tsc")

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        runner = shutil.which("tsx") or shutil.which("ts-node")
        if not runner:
            return AdapterResult(False, "NOT RUN - no TypeScript runner available",
                                 diagnostics=["tsx or ts-node executable not found"])
        try:
            proc = _run([runner, str(path)], cwd=str(cwd), timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        return AdapterResult(proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or ""))[:20000],
                             diagnostics=[] if proc.returncode == 0 else [f"exit {proc.returncode}"])


_COMPILER_WRAPPERS = {"ccache", "sccache", "distcc", "icecc"}


def _c_compiler(cpp: bool) -> str | None:
    return (shutil.which("clang++") or shutil.which("g++")) if cpp else (shutil.which("clang") or shutil.which("gcc"))


def _c_family_diagnostics(path: Path, text: str, cpp: bool) -> AdapterResult:
    """Syntax-check proposed C/C++ text with the project's recorded flags when available.

    A compile_commands.json entry for the file (or, for a header, a neighbouring source)
    supplies the flags; without one the check is best-effort and non-blocking. Only errors
    located in the edited file fail the check.
    """
    path = Path(path)
    label = "C++" if cpp else "C"
    entry, _exact = _compile_database_entry(path)
    generic_header = path.suffix.lower() == ".h"
    if generic_header:
        cpp = _header_is_cpp(path, text, entry)
    compiler = _c_compiler(cpp)
    if not compiler:
        return AdapterResult(False, f"NOT RUN - {label} compiler unavailable", unsupported=["diagnostics"],
                             diagnostics=["clang++/g++ executable not found" if cpp else "clang/gcc executable not found"])
    language_flags = ["-x", "c++" if cpp else "c"] if generic_header else []
    try:
        with _candidate_source(path, text) as candidate:
            if entry is not None:
                args = _database_arguments(entry)
                while args and Path(args[0]).name.lower().removesuffix(".exe") in _COMPILER_WRAPPERS:
                    args = args[1:]
                if not args or not (shutil.which(args[0]) or Path(args[0]).is_file()):
                    args = [compiler, *args[1:]]
                args += ["-fsyntax-only", *language_flags, str(candidate)]
                cwd = entry["directory"] if Path(entry["directory"]).is_dir() else None
            else:
                includes = ["-I", str(path.parent)]
                for directory in _ancestors_within_project(path):
                    if (directory / "include").is_dir():
                        includes += ["-I", str(directory / "include")]
                args = [compiler, *includes, "-fsyntax-only", *language_flags, str(candidate)]
                cwd = None
            proc = _run(args, cwd=cwd, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        return AdapterResult(False, f"NOT RUN - {label} diagnostics timed out", diagnostics=["timeout"])
    except OSError as exc:
        return AdapterResult(False, diagnostics=[f"cannot run {label} diagnostics: {exc}"])
    return _compiler_verdict(proc, candidate, path, _GCC_DIAGNOSTIC, best_effort=entry is None,
                             tool=Path(args[0]).name)


def _c_family_execute(path: Path, cwd: Path, timeout: int, cpp: bool) -> AdapterResult:
    label = "C++" if cpp else "C"
    compiler = _c_compiler(cpp)
    if not compiler:
        return AdapterResult(False, f"NOT RUN - {label} compiler unavailable",
                             diagnostics=["clang++/g++ executable not found" if cpp else "clang/gcc executable not found"])
    with tempfile.TemporaryDirectory(prefix="nsoh-cpp-run-" if cpp else "nsoh-c-run-") as td:
        exe = Path(td) / ("program.exe" if os.name == "nt" else "program")
        try:
            build = _run([compiler, str(path), "-o", str(exe)], cwd=str(cwd), timeout=timeout)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, f"{label} build timed out after {timeout}s",
                                 diagnostics=[f"build timeout after {timeout}s"])
        except OSError as exc:
            return AdapterResult(False, f"cannot run {label} compiler: {exc}", diagnostics=[str(exc)])
        if build.returncode != 0:
            return AdapterResult(False, build.stdout or build.stderr,
                                 diagnostics=[build.stderr or build.stdout or f"compiler exited {build.returncode}"])
        try:
            run = _run([str(exe)], cwd=str(cwd), timeout=timeout)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
    return AdapterResult(run.returncode == 0, ((run.stdout or "") + (run.stderr or ""))[:20000],
                         diagnostics=[] if run.returncode == 0 else [f"exit {run.returncode}"])


def _clang_format(args: list[str], text: str) -> AdapterResult:
    try:
        proc = _run(args, input_text=text, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return AdapterResult(False, diagnostics=[f"format failed: {type(exc).__name__}: {exc}"])
    if proc.returncode:
        return AdapterResult(False, proc.stderr.strip(), diagnostics=[proc.stderr.strip() or "clang-format failed"])
    return AdapterResult(True, proc.stdout)


class CAdapter(LanguageAdapter):
    language = "c"
    extensions = (".c", ".h")

    def capabilities(self) -> dict[str, bool]:
        compiler = shutil.which("clang") or shutil.which("gcc")
        return {"parse": True, "symbols": True, "diagnostics": bool(compiler),
                "format": bool(shutil.which("clang-format")), "execute": bool(compiler),
                "edit": False, "notebook": False}

    def format(self, path: Path, text: str) -> AdapterResult:
        formatter = shutil.which("clang-format")
        if not formatter:
            return AdapterResult(False, "NOT RUN - clang-format unavailable",
                                 unsupported=["format"], diagnostics=["clang-format executable not found"])
        return _clang_format([formatter, f"--assume-filename={path}"], text)

    def parse(self, path: Path, text: str) -> AdapterResult:
        if Path(path).suffix.lower() == ".h":
            entry, _exact = _compile_database_entry(Path(path))
            if _header_is_cpp(Path(path), text, entry):
                return CppAdapter().parse(Path(path), text)
        return AdapterResult(True, symbols=_c_family_function_symbols(path, text, cpp=False))

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        return _c_family_diagnostics(path, text, cpp=False)

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        return _c_family_execute(path, cwd, timeout, cpp=False)


_CPP_CLASS = re.compile(
    r"(?m)^[ \t]*(?:template[ \t]*<[^;{}]*?>\s*)?(?P<keyword>class|struct)\s+"
    r"(?:(?:alignas\s*\([^()]*\)|\[\[[^\]]*\]\]|__attribute__\s*\(\([^()]*\)\)|__declspec\s*\([^()]*\))\s*)*"
    r"(?:[A-Z_][A-Z0-9_]*\s+(?=[A-Za-z_]))?(?P<name>[A-Za-z_]\w*)(?:\s*<[^;{}]*?>)?(?:\s+final)?\s*"
    r"(?::(?!:)[^;{}]*)?\{")


class CppAdapter(CAdapter):
    language = "cpp"
    extensions = (".cpp", ".cc", ".cxx", ".c++", ".hpp", ".hh", ".hxx", ".h++")

    def capabilities(self) -> dict[str, bool]:
        compiler = shutil.which("clang++") or shutil.which("g++")
        return {"parse": True, "symbols": True, "diagnostics": bool(compiler),
                "format": bool(shutil.which("clang-format")), "execute": bool(compiler),
                "edit": False, "notebook": False}

    def format(self, path: Path, text: str) -> AdapterResult:
        formatter = shutil.which("clang-format")
        if not formatter:
            return AdapterResult(False, "NOT RUN - clang-format unavailable",
                                 unsupported=["format"], diagnostics=["clang-format executable not found"])
        return _clang_format([formatter], text)

    def parse(self, path: Path, text: str) -> AdapterResult:
        masked = _mask_c_family_comments_and_strings(text)
        symbols = _c_family_function_symbols(path, text, cpp=True, masked=masked)
        lines = _LineIndex(text)
        for match in _CPP_CLASS.finditer(masked):
            line = lines.line(match.start("keyword"))
            symbols.append(SymbolMetadata(match.group("name"), "class", str(path), line, line))
        symbols.sort(key=lambda symbol: (symbol.lineno, symbol.end_lineno, symbol.kind, symbol.name))
        return AdapterResult(True, symbols=symbols)

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        return _c_family_diagnostics(path, text, cpp=True)

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        return _c_family_execute(path, cwd, timeout, cpp=True)


_MATLAB_BLOCK_COMMENT = re.compile(r"(?ms)^[ \t]*%\{[ \t]*\r?$.*?^[ \t]*%\}[ \t]*\r?$")
_MATLAB_FUNCTION = (r"(?m)^[ \t]*(?P<keyword>function)[ \t]+"
                    r"(?:(?:\[[^\]\n]*\]|[A-Za-z]\w*)[ \t]*=[ \t]*)?(?P<name>[A-Za-z]\w*(?:\.[A-Za-z]\w*)?)")
_MATLAB_CLASSDEF = r"(?m)^[ \t]*(?P<keyword>classdef)\b[ \t]*(?:\([^)\n]*\)[ \t]*)?(?P<name>[A-Za-z]\w*)"
_MATLAB_FINDING = re.compile(r"^L\s+\d+\s+\(C\s+[\d-]+\):\s*(?P<message>.*)$")
_MATLAB_ERROR_FINDING = re.compile(
    r"parse error|invalid syntax|causing invalid|invalid use|invalid matlab|unbalanced|"
    r"missing a closing|not terminated|unterminated|unexpected matlab|incomplete", re.I)


def _matlab_checkcode_verdict(proc) -> AdapterResult:
    """checkcode exits 0 even with findings: read errors from its output.

    Findings that are syntax errors (parse errors, invalid syntax, unbalanced brackets) fail
    the check; other findings are style warnings and are reported without failing it.
    """
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    errors = []
    for line in output.splitlines():
        line = line.strip()
        finding = _MATLAB_FINDING.match(line)
        if finding and _MATLAB_ERROR_FINDING.search(finding.group("message")):
            errors.append(line)
        elif not finding and re.match(r"^(?:Error\b|Error using\b|Error:)", line):
            errors.append(line)
    if proc.returncode != 0 and not errors:
        errors.append(output or f"MATLAB exited {proc.returncode}")
    return AdapterResult(not errors, output, diagnostics=errors)


class MatlabAdapter(RegexAdapter):
    language = "matlab"
    extensions = (".m",)

    def capabilities(self) -> dict[str, bool]:
        matlab = shutil.which("matlab")
        runtime = matlab or shutil.which("octave")
        return {"parse": True, "symbols": True, "diagnostics": bool(matlab),
                "format": False, "execute": bool(runtime), "edit": False, "notebook": False}

    def parse(self, path: Path, text: str) -> AdapterResult:
        masked = _MATLAB_BLOCK_COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)
        symbols = self._symbols(path, masked, (
            (_MATLAB_FUNCTION, "function", "name"),
            (_MATLAB_CLASSDEF, "class", "name"),
        ))
        symbols.sort(key=lambda symbol: symbol.lineno)
        return AdapterResult(True, symbols=symbols)

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        matlab = shutil.which("matlab")
        if not matlab:
            return AdapterResult(False, "NOT RUN - static MATLAB diagnostics require MATLAB checkcode",
                                 unsupported=["diagnostics"],
                                 diagnostics=["Octave source() executes code and is not used as a syntax-only checker"])
        try:
            with _candidate_source(path, text) as candidate:
                matlab_path = str(candidate).replace("\\", "/")
                command = f"checkcode({_matlab_string_literal(matlab_path)})"
                proc = _run([matlab, "-batch", command], timeout=90, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - MATLAB diagnostics timed out", diagnostics=["timeout"])
        except OSError as exc:
            return AdapterResult(False, diagnostics=[f"cannot run MATLAB diagnostics: {exc}"])
        return _matlab_checkcode_verdict(proc)

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        octave = shutil.which("octave")
        matlab = shutil.which("matlab")
        try:
            if octave:
                proc = _run([octave, "--quiet", str(path)], cwd=str(cwd), timeout=timeout)
            elif matlab:
                matlab_path = str(Path(path).resolve())
                command = f"run({_matlab_string_literal(matlab_path)})"
                proc = _run([matlab, "-batch", command], cwd=str(cwd), timeout=timeout)
            else:
                return AdapterResult(False, "NOT RUN - MATLAB/Octave unavailable",
                                     diagnostics=["matlab/octave executable not found"])
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        return AdapterResult(proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or ""))[:20000],
                             diagnostics=[] if proc.returncode == 0 else [f"exit {proc.returncode}"])
