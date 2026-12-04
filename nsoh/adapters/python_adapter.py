"""Python reference implementation of the language-adapter interface."""
from __future__ import annotations

import ast
from pathlib import Path

from ..input_broker import InputBroker, run_interactive_python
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

    def execute(self, path: Path, cwd: Path, timeout: int = 120,
                input_handler=None, llm=None, task: str = "", emit=None) -> AdapterResult:
        """Execute Python with NSOH's shared live input policy; unresolved input fails closed."""
        try:
            source = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            return AdapterResult(False, "NOT RUN - cannot read Python source", diagnostics=[str(exc)])
        broker = InputBroker(ask=input_handler, llm=llm, task=task, code=source, emit=emit)
        result = run_interactive_python(source, cwd, timeout=timeout, broker=broker)
        output = result.output or "(no output)"
        if result.input_count:
            output += f"\n[input broker] serviced {result.input_count} live input request(s)"
        if result.error:
            output += f"\n{result.error}"
        return AdapterResult(result.returncode == 0, output[:20000],
                             diagnostics=[] if result.returncode == 0 else [f"exit {result.returncode}"])
