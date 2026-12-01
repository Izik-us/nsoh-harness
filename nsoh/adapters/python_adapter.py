"""Python reference implementation of the language-adapter interface."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

from .base import AdapterResult, LanguageAdapter, SymbolMetadata


class PythonAdapter(LanguageAdapter):
    language = "python"
    extensions = (".py",)

    def capabilities(self) -> dict[str, bool]:
        return {"parse": True, "symbols": True, "diagnostics": True,
                "format": False, "execute": True, "edit": False, "notebook": False}

    def parse(self, path: Path, text: str) -> AdapterResult:
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError as exc:
            return AdapterResult(False, diagnostics=[f"{exc.lineno}:{exc.offset or 1}: {exc.msg}"], data=exc)
        symbols = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                parent = next((owner.name for owner in ast.walk(tree)
                               if isinstance(owner, ast.ClassDef)
                               and node in ast.iter_child_nodes(owner)), None)
                if parent:
                    kind = "method"
                symbols.append(SymbolMetadata(node.name, kind, str(path),
                                              getattr(node, "lineno", 1),
                                              getattr(node, "end_lineno", getattr(node, "lineno", 1)),
                                              parent))
        return AdapterResult(True, data=tree, symbols=symbols)

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        return self.parse(path, text)

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        try:
            proc = subprocess.run([sys.executable, str(path)], cwd=str(cwd), capture_output=True,
                                  text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - execution timed out", diagnostics=["timeout"])
        output = (proc.stdout or "") + (proc.stderr or "")
        return AdapterResult(proc.returncode == 0, output[:20000],
                             diagnostics=[] if proc.returncode == 0 else [f"exit {proc.returncode}"])
