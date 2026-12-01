"""Safe JSON-level Jupyter notebook parsing and cell editing."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

from .base import AdapterResult, LanguageAdapter, SymbolMetadata


def parse_notebook(path: Path, text: str) -> AdapterResult:
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        return AdapterResult(False, diagnostics=[f"line {exc.lineno}: {exc.msg}"])
    if not isinstance(doc, dict) or doc.get("nbformat") is None or not isinstance(doc.get("cells"), list):
        return AdapterResult(False, diagnostics=["invalid notebook: nbformat and cells are required"])
    summary = []
    for index, cell in enumerate(doc["cells"]):
        if not isinstance(cell, dict) or cell.get("cell_type") not in {"code", "markdown", "raw"}:
            return AdapterResult(False, diagnostics=[f"invalid cell {index}: unsupported or missing cell_type"])
        source = cell.get("source", [])
        if isinstance(source, list):
            source = "".join(str(part) for part in source)
        elif not isinstance(source, str):
            return AdapterResult(False, diagnostics=[f"invalid cell {index}: source must be a string or array"])
        summary.append({"index": index, "id": cell.get("id"),
                        "cell_type": cell["cell_type"], "source": source[:500],
                        "execution_count": cell.get("execution_count")})
    return AdapterResult(True, data={"document": doc, "summary": summary})


def replace_cell(path: Path, text: str, index: int, source: str) -> AdapterResult:
    parsed = parse_notebook(path, text)
    if not parsed.ok:
        return parsed
    doc = deepcopy(parsed.data["document"])
    if index < 0 or index >= len(doc["cells"]):
        return AdapterResult(False, diagnostics=[f"cell index out of range: {index}"])
    doc["cells"][index]["source"] = source
    try:
        rendered = json.dumps(doc, ensure_ascii=False, indent=1)
    except (TypeError, ValueError) as exc:
        return AdapterResult(False, diagnostics=[f"cannot serialize notebook: {exc}"])
    return AdapterResult(True, data=rendered)


def execute_notebook(path: Path, cwd: Path | None = None, timeout: int = 600,
                     output_limit: int = 20_000) -> AdapterResult:
    path = Path(path).resolve()
    cwd = (cwd or path.parent).resolve()
    if not path.is_file():
        return AdapterResult(False, "NOT RUN - notebook does not exist",
                             diagnostics=[str(path)])
    jupyter = shutil.which("jupyter")
    if not jupyter:
        return AdapterResult(False, "NOT RUN - Jupyter execution is unavailable",
                             diagnostics=["Jupyter executable not found"])
    with tempfile.TemporaryDirectory(prefix="nsoh-notebook-") as td:
        out = Path(td)
        copied = out / path.name
        shutil.copy2(path, copied)
        try:
            proc = subprocess.run(
                [jupyter, "nbconvert", "--to", "notebook", "--execute",
                 "--output", "executed.ipynb",
                 f"--ExecutePreprocessor.timeout={max(1, min(timeout, 3600))}",
                 str(copied)],
                cwd=str(cwd), capture_output=True, text=True, timeout=timeout + 10, check=False,
            )
        except subprocess.TimeoutExpired:
            return AdapterResult(False, "NOT RUN - notebook execution timed out",
                                 diagnostics=["timeout"])
        except OSError as exc:
            return AdapterResult(False, f"NOT RUN - cannot start Jupyter: {exc}",
                                 diagnostics=[type(exc).__name__])
        text = "\n".join(part for part in (proc.stdout or "", proc.stderr or "") if part).strip()
        if proc.returncode != 0:
            return AdapterResult(False, "NOT RUN - notebook execution failed"
                                 if "NoSuchKernel" in text or "Kernel not found" in text
                                 else f"FAILED - notebook execution exited {proc.returncode}",
                                 text[:output_limit], diagnostics=[text[:output_limit]])
        executed = out / "executed.ipynb"
        data = None
        if executed.exists():
            data = executed.read_bytes()[:output_limit]
        return AdapterResult(True, text[:output_limit] or "PASSED - notebook executed",
                             data=data)


class NotebookAdapter(LanguageAdapter):
    language = "jupyter"
    extensions = (".ipynb",)

    def capabilities(self) -> dict[str, bool]:
        return {"parse": True, "symbols": True, "diagnostics": True,
                "format": False, "execute": bool(shutil.which("jupyter")),
                "edit": True, "notebook": True}

    def parse(self, path: Path, text: str) -> AdapterResult:
        return parse_notebook(path, text)

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        return parse_notebook(path, text)

    def execute(self, path: Path, cwd: Path, timeout: int = 120) -> AdapterResult:
        return execute_notebook(path, cwd, timeout)

    def edit(self, path: Path, operation: dict) -> AdapterResult:
        try:
            index = int(operation["cell_index"])
            source = operation["source"]
            if not isinstance(source, str):
                return AdapterResult(False, diagnostics=["cell source must be a string"])
            text = Path(path).read_text(encoding="utf-8")
        except (KeyError, TypeError, ValueError, OSError) as exc:
            return AdapterResult(False, diagnostics=[f"invalid notebook edit: {exc}"])
        return replace_cell(Path(path), text, index, source)

    def symbols(self, path: Path, text: str) -> list[SymbolMetadata]:
        parsed = parse_notebook(path, text)
        if not parsed.ok:
            return []
        out = []
        for cell in parsed.data["summary"]:
            if cell["cell_type"] != "code":
                continue
            out.append(SymbolMetadata(f"cell:{cell['index']}", "notebook-cell",
                                      str(path), cell["index"] + 1, cell["index"] + 1,
                                      metadata={"id": cell["id"], "execution_count": cell["execution_count"]}))
        return out
