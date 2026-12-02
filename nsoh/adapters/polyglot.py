"""Deterministic lightweight adapters for JavaScript, TypeScript, C/C++, and MATLAB/Octave."""
from __future__ import annotations

import re
import shutil
from contextlib import contextmanager
import subprocess
import tempfile
from pathlib import Path

from .base import AdapterResult, LanguageAdapter, SymbolMetadata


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
        out = []
        for pattern, kind, name_group in patterns:
            for match in re.finditer(pattern, text, re.M):
                name = match.group(name_group)
                line = text.count("\n", 0, match.start()) + 1
                out.append(SymbolMetadata(name, kind, str(path), line, line))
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


def _mask_c_family_comments_and_strings(text: str) -> str:
    """Blank comments and quoted literals while preserving offsets and line numbers."""
    chars = list(text)
    i = 0
    while i < len(text):
        if text.startswith("//", i):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            for pos in range(i, end):
                chars[pos] = " "
            i = end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = len(text) if end < 0 else end + 2
            for pos in range(i, end):
                if text[pos] != "\n":
                    chars[pos] = " "
            i = end
            continue
        if text[i] in {"'", '"'}:
            quote = text[i]
            start = i
            i += 1
            while i < len(text):
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    i += 1
                    break
                i += 1
            for pos in range(start, min(i, len(text))):
                if text[pos] != "\n":
                    chars[pos] = " "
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
    """Recognize a function declarator before a block, excluding control statements."""
    lines = [line for line in header.splitlines() if not line.lstrip().startswith("#")]
    candidate = "\n".join(lines).strip()
    if not candidate:
        return None

    for match in reversed(list(_C_FUNCTION_NAME.finditer(candidate))):
        qualified_name = match.group("name")
        simple_name = qualified_name.rsplit("::", 1)[-1]
        if simple_name in _C_CONTROL_WORDS:
            continue

        opening = candidate.find("(", match.end("name"))
        closing = _matching_paren(candidate, opening)
        if closing is None:
            continue
        suffix = candidate[closing + 1:].strip()
        if suffix and not re.match(
            r"^(?:(?:const|volatile|noexcept|override|final|try|throw|requires)\b|&&?|->|__attribute__|__declspec)",
            suffix,
        ):
            continue

        prefix = candidate[:match.start("name")].strip()
        template_prefix = re.sub(r"\btemplate\s*<[^>]*>", "", prefix, flags=re.S)
        if re.search(r"\b(?:return|throw|co_return|new|delete)\b", template_prefix):
            continue
        if "=" in template_prefix:
            continue
        if not prefix:
            parts = qualified_name.split("::")
            if not cpp or len(parts) < 2 or parts[-1] != parts[-2]:
                continue
        elif not re.search(r"[A-Za-z_]\w*", template_prefix):
            continue
        return simple_name
    return None


def _c_family_function_symbols(path: Path, text: str, cpp: bool = False) -> list[SymbolMetadata]:
    """Extract function definitions with complete brace-delimited source ranges.

    This is a lightweight structural parser, not a replacement for Clang/tree-sitter.
    """
    masked = _mask_c_family_comments_and_strings(text)
    pairs = _brace_pairs(masked)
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
                start_line = text.count("\n", 0, start_offset) + 1
                end_line = text.count("\n", 0, closing) + 1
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


class JavaScriptAdapter(RegexAdapter):
    language = "javascript"
    extensions = (".js", ".jsx", ".mjs", ".cjs")

    def capabilities(self) -> dict[str, bool]:
        return {"parse": True, "symbols": True, "diagnostics": bool(shutil.which("node") or shutil.which("tsc")),
                "format": False, "execute": bool(shutil.which("node")), "edit": False, "notebook": False}

    def parse(self, path: Path, text: str) -> AdapterResult:
        symbols = self._symbols(path, text, (
            (r"\b(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", "function", 1),
            (r"\b(?:export\s+)?class\s+([A-Za-z_$][\w$]*)", "class", 1),
            (r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^;]*\)\s*=>", "function", 1),
        ))
        return AdapterResult(True, symbols=symbols)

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
                        proc = subprocess.run(
                            [tsc, "--pretty", "false", "--noEmit", "--allowJs",
                             "--jsx", "preserve", "--skipLibCheck",
                             str(candidate), str(jsx_types)],
                            capture_output=True, text=True, timeout=60, check=False,
                        )
            else:
                suffix = Path(path).suffix
                if suffix.lower() == ".jsx":
                    suffix = ".mjs" if re.search(r"(?m)^\s*(?:import|export)\b", text) else ".js"
                with _candidate_source(path, text, suffix=suffix) as candidate:
                    proc = subprocess.run([node, "--check", str(candidate)],
                                          capture_output=True, text=True, timeout=30, check=False)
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
            proc = subprocess.run([node, str(path)], cwd=str(cwd), capture_output=True,
                                  text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        return AdapterResult(proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or ""))[:20000],
                             diagnostics=[] if proc.returncode == 0 else [f"exit {proc.returncode}"])


class TypeScriptAdapter(JavaScriptAdapter):
    language = "typescript"
    extensions = (".ts", ".tsx")

    def capabilities(self) -> dict[str, bool]:
        return {"parse": True, "symbols": True, "diagnostics": bool(shutil.which("tsc")),
                "format": False, "execute": bool(shutil.which("tsx") or shutil.which("ts-node")),
                "edit": False, "notebook": False}

    def parse(self, path: Path, text: str) -> AdapterResult:
        base = super().parse(path, text)
        extra = self._symbols(path, text, (
            (r"\b(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)", "interface", 1),
            (r"\b(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*=", "type", 1),
        ))
        base.symbols.extend(extra)
        return base

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        tsc = shutil.which("tsc")
        if not tsc:
            return AdapterResult(False, "NOT RUN - TypeScript compiler is unavailable",
                                 unsupported=["diagnostics"], diagnostics=["tsc executable not found"])
        try:
            with _candidate_source(path, text) as candidate:
                args = [tsc, "--pretty", "false", "--noEmit"]
                if path.suffix.lower() == ".tsx":
                    args.extend(["--jsx", "preserve"])
                    with _candidate_jsx_types(path) as jsx_types:
                        args.extend([str(candidate), str(jsx_types)])
                        proc = subprocess.run(
                            args, capture_output=True, text=True, timeout=60, check=False
                        )
                else:
                    args.append(str(candidate))
                    proc = subprocess.run(
                        args, capture_output=True, text=True, timeout=60, check=False
                    )
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - TypeScript diagnostics timed out", diagnostics=["timeout"])
        except OSError as exc:
            return AdapterResult(False, diagnostics=[f"cannot run TypeScript diagnostics: {exc}"])
        output = (proc.stdout or "") + (proc.stderr or "")
        return AdapterResult(proc.returncode == 0, output.strip(),
                             diagnostics=[] if proc.returncode == 0 else [output.strip() or f"tsc exited {proc.returncode}"])

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        runner = shutil.which("tsx") or shutil.which("ts-node")
        if not runner:
            return AdapterResult(False, "NOT RUN - no TypeScript runner available",
                                 diagnostics=["tsx or ts-node executable not found"])
        try:
            proc = subprocess.run([runner, str(path)], cwd=str(cwd), capture_output=True,
                                  text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        return AdapterResult(proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or ""))[:20000],
                             diagnostics=[] if proc.returncode == 0 else [f"exit {proc.returncode}"])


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
        try:
            proc = subprocess.run([formatter, f"--assume-filename={path}"], input=text, capture_output=True, text=True,
                                  timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AdapterResult(False, diagnostics=[f"format failed: {type(exc).__name__}: {exc}"])
        if proc.returncode:
            return AdapterResult(False, proc.stderr.strip(), diagnostics=[proc.stderr.strip() or "clang-format failed"])
        return AdapterResult(True, proc.stdout)

    def parse(self, path: Path, text: str) -> AdapterResult:
        return AdapterResult(True, symbols=_c_family_function_symbols(path, text, cpp=False))

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        compiler = shutil.which("clang") or shutil.which("gcc")
        if not compiler:
            return AdapterResult(False, "NOT RUN - C compiler unavailable",
                                 unsupported=["diagnostics"], diagnostics=["clang/gcc executable not found"])
        try:
            with _candidate_source(path, text) as candidate:
                proc = subprocess.run([compiler, "-I", str(path.parent), "-fsyntax-only", str(candidate)],
                                      capture_output=True, text=True, timeout=60, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - C diagnostics timed out", diagnostics=["timeout"])
        except OSError as exc:
            return AdapterResult(False, diagnostics=[f"cannot run C diagnostics: {exc}"])
        output = (proc.stdout or "") + (proc.stderr or "")
        return AdapterResult(proc.returncode == 0, output.strip(),
                             diagnostics=[] if proc.returncode == 0 else [output.strip() or f"compiler exited {proc.returncode}"])

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        compiler = shutil.which("clang") or shutil.which("gcc")
        if not compiler:
            return AdapterResult(False, "NOT RUN - C compiler unavailable",
                                 diagnostics=["clang/gcc executable not found"])
        with tempfile.TemporaryDirectory(prefix="nsoh-c-run-") as td:
            exe = Path(td) / ("program.exe" if __import__("os").name == "nt" else "program")
            build = subprocess.run([compiler, str(path), "-o", str(exe)],
                                   cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
            if build.returncode != 0:
                return AdapterResult(False, build.stdout or build.stderr,
                                     diagnostics=[build.stderr or build.stdout])
            try:
                run = subprocess.run([str(exe)], cwd=str(cwd), capture_output=True,
                                     text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        return AdapterResult(run.returncode == 0, ((run.stdout or "") + (run.stderr or ""))[:20000],
                             diagnostics=[] if run.returncode == 0 else [f"exit {run.returncode}"])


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
        try:
            proc = subprocess.run([formatter], input=text, capture_output=True, text=True,
                                  timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AdapterResult(False, diagnostics=[f"format failed: {type(exc).__name__}: {exc}"])
        if proc.returncode:
            return AdapterResult(False, proc.stderr.strip(), diagnostics=[proc.stderr.strip() or "clang-format failed"])
        return AdapterResult(True, proc.stdout)

    def parse(self, path: Path, text: str) -> AdapterResult:
        masked = _mask_c_family_comments_and_strings(text)
        symbols = _c_family_function_symbols(path, text, cpp=True)
        for match in re.finditer(r"(?m)^\s*(?:class|struct)\s+([A-Za-z_]\w*)", masked):
            line = text.count("\n", 0, match.start()) + 1
            symbols.append(SymbolMetadata(match.group(1), "class", str(path), line, line))
        symbols.sort(key=lambda symbol: (symbol.lineno, symbol.end_lineno, symbol.kind, symbol.name))
        return AdapterResult(True, symbols=symbols)

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        compiler = shutil.which("clang++") or shutil.which("g++")
        if not compiler:
            return AdapterResult(False, "NOT RUN - C++ compiler unavailable",
                                 unsupported=["diagnostics"], diagnostics=["clang++/g++ executable not found"])
        try:
            with _candidate_source(path, text) as candidate:
                proc = subprocess.run([compiler, "-I", str(path.parent), "-fsyntax-only", str(candidate)],
                                      capture_output=True, text=True, timeout=60, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - C++ diagnostics timed out", diagnostics=["timeout"])
        except OSError as exc:
            return AdapterResult(False, diagnostics=[f"cannot run C++ diagnostics: {exc}"])
        output = (proc.stdout or "") + (proc.stderr or "")
        return AdapterResult(proc.returncode == 0, output.strip(),
                             diagnostics=[] if proc.returncode == 0 else [output.strip() or f"compiler exited {proc.returncode}"])

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        compiler = shutil.which("clang++") or shutil.which("g++")
        if not compiler:
            return AdapterResult(False, "NOT RUN - C++ compiler unavailable",
                                 diagnostics=["clang++/g++ executable not found"])
        with tempfile.TemporaryDirectory(prefix="nsoh-cpp-run-") as td:
            exe = Path(td) / ("program.exe" if __import__("os").name == "nt" else "program")
            build = subprocess.run([compiler, str(path), "-o", str(exe)],
                                   cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
            if build.returncode != 0:
                return AdapterResult(False, build.stdout or build.stderr,
                                     diagnostics=[build.stderr or build.stdout])
            try:
                run = subprocess.run([str(exe)], cwd=str(cwd), capture_output=True,
                                     text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        return AdapterResult(run.returncode == 0, ((run.stdout or "") + (run.stderr or ""))[:20000],
                             diagnostics=[] if run.returncode == 0 else [f"exit {run.returncode}"])


class MatlabAdapter(RegexAdapter):
    language = "matlab"
    extensions = (".m",)

    def capabilities(self) -> dict[str, bool]:
        matlab = shutil.which("matlab")
        runtime = matlab or shutil.which("octave")
        return {"parse": True, "symbols": True, "diagnostics": bool(matlab),
                "format": False, "execute": bool(runtime), "edit": False, "notebook": False}

    def parse(self, path: Path, text: str) -> AdapterResult:
        symbols = self._symbols(path, text, (
            (r"(?m)^\s*function\s+(?:\[?[^\]=]+?\]?\s*=\s*)?([A-Za-z]\w*)\s*(?:\(.*?\))?", "function", 1),
            (r"(?m)^\s*classdef\s+([A-Za-z]\w*)", "class", 1),
        ))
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
                proc = subprocess.run(
                    [matlab, "-batch", command],
                    capture_output=True, text=True, timeout=90, check=False,
                )
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - MATLAB diagnostics timed out", diagnostics=["timeout"])
        except OSError as exc:
            return AdapterResult(False, diagnostics=[f"cannot run MATLAB diagnostics: {exc}"])
        output = (proc.stdout or "") + (proc.stderr or "")
        return AdapterResult(proc.returncode == 0, output.strip(),
                             diagnostics=[] if proc.returncode == 0 else [output.strip() or f"MATLAB exited {proc.returncode}"])

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        octave = shutil.which("octave")
        matlab = shutil.which("matlab")
        try:
            if octave:
                proc = subprocess.run([octave, "--quiet", str(path)], cwd=str(cwd),
                                      capture_output=True, text=True, timeout=timeout)
            elif matlab:
                matlab_path = str(Path(path).resolve())
                command = f"run({_matlab_string_literal(matlab_path)})"
                proc = subprocess.run([matlab, "-batch", command],
                                      cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
            else:
                return AdapterResult(False, "NOT RUN - MATLAB/Octave unavailable",
                                     diagnostics=["matlab/octave executable not found"])
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        return AdapterResult(proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or ""))[:20000],
                             diagnostics=[] if proc.returncode == 0 else [f"exit {proc.returncode}"])
