"""Deterministic lightweight adapters for JavaScript, TypeScript, C/C++, and MATLAB/Octave."""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .base import AdapterResult, LanguageAdapter, SymbolMetadata


class RegexAdapter(LanguageAdapter):
    def _symbols(self, path: Path, text: str, patterns: tuple[tuple[str, str, str], ...]) -> list[SymbolMetadata]:
        out = []
        for pattern, kind, name_group in patterns:
            for match in re.finditer(pattern, text, re.M):
                name = match.group(name_group)
                line = text.count("\n", 0, match.start()) + 1
                out.append(SymbolMetadata(name, kind, str(path), line, line))
        return out


class JavaScriptAdapter(RegexAdapter):
    language = "javascript"
    extensions = (".js", ".jsx", ".mjs", ".cjs")

    def capabilities(self) -> dict[str, bool]:
        return {"parse": True, "symbols": True, "diagnostics": bool(shutil.which("node")),
                "format": False, "execute": bool(shutil.which("node")), "edit": True, "notebook": False}

    def parse(self, path: Path, text: str) -> AdapterResult:
        symbols = self._symbols(path, text, (
            (r"\b(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", "function", 1),
            (r"\b(?:export\s+)?class\s+([A-Za-z_$][\w$]*)", "class", 1),
            (r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^;]*\)\s*=>", "function", 1),
        ))
        return AdapterResult(True, symbols=symbols)

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        node = shutil.which("node")
        if not node:
            return AdapterResult(False, unsupported=["diagnostics"],
                                 diagnostics=["NOT RUN - Node.js is unavailable"])
        with tempfile.TemporaryDirectory(prefix="nsoh-js-") as td:
            p = Path(td) / path.name
            p.write_text(text, encoding="utf-8")
            proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=30)
        return AdapterResult(proc.returncode == 0,
                             proc.stdout.strip() or proc.stderr.strip(),
                             diagnostics=[] if proc.returncode == 0 else [proc.stderr.strip()])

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
                "edit": True, "notebook": False}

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
        with tempfile.TemporaryDirectory(prefix="nsoh-ts-") as td:
            p = Path(td) / path.name
            p.write_text(text, encoding="utf-8")
            proc = subprocess.run([tsc, "--pretty", "false", "--noEmit", str(p)],
                                  capture_output=True, text=True, timeout=60)
        return AdapterResult(proc.returncode == 0, proc.stdout or proc.stderr,
                             diagnostics=[] if proc.returncode == 0 else [proc.stdout or proc.stderr])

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
                "edit": True, "notebook": False}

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
        symbols = []
        for match in re.finditer(r"(?m)^(?:[\w\s\*]+?\s+)?([A-Za-z_]\w*)\s*\([^;]*\)\s*\{", text):
            symbols.append(SymbolMetadata(match.group(1), "function", str(path),
                                          text.count("\n", 0, match.start()) + 1,
                                          text.count("\n", 0, match.start()) + 1))
        return AdapterResult(True, symbols=symbols)

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        compiler = shutil.which("clang") or shutil.which("gcc")
        if not compiler:
            return AdapterResult(False, "NOT RUN - C compiler unavailable",
                                 diagnostics=["clang/gcc executable not found"])
        with tempfile.TemporaryDirectory(prefix="nsoh-c-") as td:
            p = Path(td) / path.name
            p.write_text(text, encoding="utf-8")
            proc = subprocess.run([compiler, "-fsyntax-only", str(p)],
                                  capture_output=True, text=True, timeout=60)
        return AdapterResult(proc.returncode == 0, proc.stdout or proc.stderr,
                             diagnostics=[] if proc.returncode == 0 else [proc.stderr or proc.stdout])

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
                "edit": True, "notebook": False}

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
        symbols = []
        patterns = (
            (r"(?m)^[\w:<>, &*~]+\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:const\s*)?\{", "method"),
            (r"(?m)^\s*(?:class|struct)\s+([A-Za-z_]\w*)", "class"),
        )
        for pattern, kind in patterns:
            for match in re.finditer(pattern, text):
                symbols.append(SymbolMetadata(match.group(1), kind, str(path),
                                              text.count("\n", 0, match.start()) + 1,
                                              text.count("\n", 0, match.start()) + 1))
        return AdapterResult(True, symbols=symbols)

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        compiler = shutil.which("clang++") or shutil.which("g++")
        if not compiler:
            return AdapterResult(False, "NOT RUN - C++ compiler unavailable",
                                 diagnostics=["clang++/g++ executable not found"])
        with tempfile.TemporaryDirectory(prefix="nsoh-cpp-") as td:
            p = Path(td) / path.name
            p.write_text(text, encoding="utf-8")
            proc = subprocess.run([compiler, "-fsyntax-only", str(p)],
                                  capture_output=True, text=True, timeout=60)
        return AdapterResult(proc.returncode == 0, proc.stdout or proc.stderr,
                             diagnostics=[] if proc.returncode == 0 else [proc.stderr or proc.stdout])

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
                "format": False, "execute": bool(runtime), "edit": True, "notebook": False}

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
            with tempfile.TemporaryDirectory(prefix="nsoh-matlab-check-") as td:
                candidate = Path(td) / (path.stem + ".m")
                candidate.write_text(text, encoding="utf-8")
                escaped = str(candidate).replace("\\", "/").replace("'", "''")
                proc = subprocess.run(
                    [matlab, "-batch", f"checkcode('{escaped}')"],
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
                proc = subprocess.run([matlab, "-batch", f"run('{str(path).replace(chr(39), chr(92)+chr(39))}')"],
                                      cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
            else:
                return AdapterResult(False, "NOT RUN - MATLAB/Octave unavailable",
                                     diagnostics=["matlab/octave executable not found"])
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        return AdapterResult(proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or ""))[:20000],
                             diagnostics=[] if proc.returncode == 0 else [f"exit {proc.returncode}"])
