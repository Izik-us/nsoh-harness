"""Safe JSON-level Jupyter notebook parsing and cell editing."""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import re
import sys
import tempfile
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

from ..utilities.shell import run_shell
from .base import AdapterResult, LanguageAdapter, SymbolMetadata


def parse_notebook(path: Path, text: str) -> AdapterResult:
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        return AdapterResult(False, diagnostics=[f"line {exc.lineno}: {exc.msg}"])
    except RecursionError:
        return AdapterResult(False, diagnostics=["invalid notebook: JSON is nested too deeply"])
    if (not isinstance(doc, dict) or doc.get("nbformat") != 4
            or not isinstance(doc.get("nbformat_minor"), int)
            or isinstance(doc.get("nbformat_minor"), bool)
            or not isinstance(doc.get("metadata"), dict)
            or not isinstance(doc.get("cells"), list)):
        return AdapterResult(False, diagnostics=[
            "invalid notebook: nbformat 4, integer nbformat_minor, metadata object, and cells array are required"
        ])
    summary = []
    seen_ids: set[str] = set()
    for index, cell in enumerate(doc["cells"]):
        if (not isinstance(cell, dict) or not isinstance(cell.get("cell_type"), str)
                or cell["cell_type"] not in {"code", "markdown", "raw"}):
            return AdapterResult(False, diagnostics=[f"invalid cell {index}: unsupported or missing cell_type"])
        if not isinstance(cell.get("metadata"), dict):
            return AdapterResult(False, diagnostics=[f"invalid cell {index}: metadata must be an object"])
        if "source" not in cell:
            return AdapterResult(False, diagnostics=[f"invalid cell {index}: source is required"])
        source = cell["source"]
        if isinstance(source, list):
            if not all(isinstance(part, str) for part in source):
                return AdapterResult(False, diagnostics=[f"invalid cell {index}: source array must contain only strings"])
            source = "".join(source)
        elif not isinstance(source, str):
            return AdapterResult(False, diagnostics=[f"invalid cell {index}: source must be a string or array of strings"])
        cell_id = cell.get("id")
        if cell_id is not None:
            if not isinstance(cell_id, str) or not cell_id:
                return AdapterResult(False, diagnostics=[f"invalid cell {index}: id must be a non-empty string"])
            if cell_id in seen_ids:
                return AdapterResult(False, diagnostics=[f"invalid notebook: duplicate cell id {cell_id!r}"])
            seen_ids.add(cell_id)
        if cell["cell_type"] == "code":
            if ("execution_count" not in cell
                    or (cell["execution_count"] is not None
                        and (isinstance(cell["execution_count"], bool)
                             or not isinstance(cell["execution_count"], int)))):
                return AdapterResult(False, diagnostics=[
                    f"invalid code cell {index}: execution_count must be an integer or null"
                ])
            if not isinstance(cell.get("outputs"), list):
                return AdapterResult(False, diagnostics=[f"invalid code cell {index}: outputs must be an array"])
        summary.append({"index": index, "id": cell_id,
                        "cell_type": cell["cell_type"], "source_length": len(source),
                        "execution_count": cell.get("execution_count")})
    return AdapterResult(True, data={"document": doc, "summary": summary})



_SURROGATE = re.compile("[\ud800-\udfff]")


def _sha256(text: str) -> str:
    """Fingerprint of cell text; lone surrogates (valid in JSON escapes) must not raise."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _detect_style(text: str) -> dict:
    """How an existing notebook file is formatted, so an edit can write it back the same way."""
    body = text.lstrip("﻿")
    m = re.match(r"\{\r?\n([ \t]*)\S", body)
    if m:
        indent = m.group(1)
        indent = len(indent) if indent and set(indent) == {" "} else (indent or 0)
        separators = None
    else:
        indent = None
        separators = (",", ":") if re.search(r'"\s*:\S', body) and '": ' not in body else None
    escaped = (all(ord(ch) < 128 for ch in body)
               and re.search(r"\\u(?:00[89a-fA-F]|0[1-9a-fA-F]|[1-9a-fA-F])", body) is not None)
    list_source = None
    try:
        doc = json.loads(text)
    except (ValueError, TypeError):
        doc = None
    cells = doc.get("cells") if isinstance(doc, dict) else None
    if isinstance(cells, list):
        forms = [isinstance(c.get("source"), list) for c in cells if isinstance(c, dict) and "source" in c]
        if forms:
            list_source = sum(forms) * 2 >= len(forms)
    return {"indent": indent, "separators": separators, "ensure_ascii": escaped,
            "trailing_newline": body.endswith("\n"), "list_source": bool(list_source),
            "sort_keys": isinstance(doc, dict) and _keys_sorted(doc)}


def _keys_sorted(value) -> bool:
    if isinstance(value, dict):
        keys = list(value)
        return keys == sorted(keys) and all(_keys_sorted(v) for v in value.values())
    if isinstance(value, list):
        return all(_keys_sorted(v) for v in value)
    return True


_DEFAULT_STYLE = {"indent": 1, "separators": None, "ensure_ascii": False, "trailing_newline": True,
                  "list_source": False, "sort_keys": False}


def _split_source(source: str) -> list[str]:
    """nbformat's multiline list form: every element but the last ends with a newline."""
    return re.findall(r"[^\n]*\n|[^\n]+$", source)


def _dump(document: dict, style: dict) -> str:
    rendered = json.dumps(document, ensure_ascii=style["ensure_ascii"], indent=style["indent"],
                          separators=style["separators"], sort_keys=style["sort_keys"])
    if _SURROGATE.search(rendered):
        # Lone surrogates can only sit inside string literals; keep them as JSON escapes so the file stays valid
        # UTF-8 and the cell text round-trips instead of becoming U+FFFD on write.
        rendered = _SURROGATE.sub(lambda m: "\\u%04x" % ord(m.group()), rendered)
    return rendered + ("\n" if style["trailing_newline"] else "")


def _supports_cell_ids(document: dict) -> bool:
    minor = document.get("nbformat_minor")
    return document.get("nbformat", 4) > 4 or (isinstance(minor, int) and minor >= 5)


def _new_cell(cell_type: str, source: str, metadata: dict | None = None,
              used_ids: set[str] | None = None, with_id: bool = True) -> dict:
    """Construct one clean nbformat cell; code cells start without stale outputs."""
    if cell_type not in {"code", "markdown", "raw"}:
        raise ValueError("cell_type must be code, markdown, or raw")
    if not isinstance(source, str):
        raise ValueError("cell source must be a string")
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError("cell metadata must be an object")
    used_ids = used_ids if used_ids is not None else set()
    cell_id = uuid.uuid4().hex[:12]
    while cell_id in used_ids:
        cell_id = uuid.uuid4().hex[:12]
    cell = {
        "cell_type": cell_type,
        "id": cell_id,
        "metadata": deepcopy(metadata),
        "source": source,
    }
    if not with_id:
        del cell["id"]
    if cell_type == "code":
        cell["execution_count"] = None
        cell["outputs"] = []
    return cell


def _validated_document(path: Path, document: dict, style: dict | None = None) -> AdapterResult:
    try:
        rendered = _dump(document, style or _DEFAULT_STYLE)
    except (TypeError, ValueError) as exc:
        return AdapterResult(False, diagnostics=[f"cannot serialize notebook: {exc}"])
    checked = parse_notebook(path, rendered)
    if not checked.ok:
        return checked
    return AdapterResult(True, data=rendered)


def build_notebook(path: Path, cells: list[dict] | None = None,
                   kernel_name: str = "python3", kernel_display_name: str = "Python 3",
                   language: str = "python") -> AdapterResult:
    """Build and validate a new nbformat 4 notebook without touching the filesystem."""
    if cells is None:
        cells = []
    if not isinstance(cells, list):
        return AdapterResult(False, diagnostics=["cells must be an array"])
    if len(cells) > 100:
        return AdapterResult(False, diagnostics=["a notebook can be created with at most 100 initial cells"])
    for name, value in (("kernel_name", kernel_name), ("kernel_display_name", kernel_display_name),
                        ("language", language)):
        if not isinstance(value, str) or not value.strip():
            return AdapterResult(False, diagnostics=[f"{name} must be a non-empty string"])

    built_cells = []
    used_ids: set[str] = set()
    for index, spec in enumerate(cells):
        if not isinstance(spec, dict):
            return AdapterResult(False, diagnostics=[f"cell {index} must be an object"])
        unknown = set(spec) - {"cell_type", "source", "metadata"}
        if unknown:
            return AdapterResult(False, diagnostics=[f"cell {index} has unsupported field(s): {', '.join(sorted(unknown))}"])
        try:
            cell_type = spec.get("cell_type")
            source = spec.get("source")
            if not isinstance(cell_type, str):
                raise ValueError("cell_type must be a string")
            if not isinstance(source, str):
                raise ValueError("source must be a string")
            cell = _new_cell(cell_type, source, spec.get("metadata"), used_ids)
        except ValueError as exc:
            return AdapterResult(False, diagnostics=[f"invalid cell {index}: {exc}"])
        used_ids.add(cast(dict[str, Any], cell)["id"])
        built_cells.append(cell)

    document = {
        "cells": built_cells,
        "metadata": {
            "kernelspec": {
                "display_name": kernel_display_name,
                "language": language,
                "name": kernel_name,
            },
            "language_info": {"name": language},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    return _validated_document(Path(path), document)


def insert_notebook_cell(path: Path, text: str, cell_type: str, source: str,
                         position: int | None = None, metadata: dict | None = None) -> AdapterResult:
    """Insert a new cell at a zero-based position; None appends without replacing existing cells."""
    parsed = parse_notebook(path, text)
    if not parsed.ok:
        return parsed
    document = cast(dict, deepcopy(parsed.data["document"]))
    cells = document["cells"]
    if position is None:
        position = len(cells)
    if isinstance(position, bool) or not isinstance(position, int):
        return AdapterResult(False, diagnostics=["position must be a zero-based integer"])
    if position < 0 or position > len(cells):
        return AdapterResult(False, diagnostics=[f"position out of range: expected 0-{len(cells)}, got {position}"])
    used_ids = {cast(str, cell.get("id")) for cell in cells
                if isinstance(cell, dict) and isinstance(cell.get("id"), str)}
    style = _detect_style(text)
    try:
        # Cell ids exist from nbformat 4.5; adding one to an older notebook makes it invalid.
        new_cell = _new_cell(cell_type, source, metadata, used_ids, with_id=_supports_cell_ids(document))
    except ValueError as exc:
        return AdapterResult(False, diagnostics=[str(exc)])
    if style["list_source"]:
        new_cell["source"] = _split_source(source)
    cells.insert(position, new_cell)
    return _validated_document(Path(path), document, style)


def _cell_source(cell: dict) -> str:
    source = cell.get("source", "")
    return "".join(str(part) for part in source) if isinstance(source, list) else str(source)


def render_notebook(path: Path, text: str, cell_index: int | None = None,
                    cell_id: str | None = None, start_cell: int = 0,
                    max_cells: int = 10, preview_chars: int = 160) -> AdapterResult:
    """Render a notebook as explicit, lossless cell-delimited context for an agent."""
    parsed = parse_notebook(path, text)
    if not parsed.ok:
        return AdapterResult(False, diagnostics=parsed.diagnostics)
    doc = cast(dict, parsed.data["document"])
    cells = doc["cells"]
    id_counts: dict[str, int] = {}
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        candidate_id = cell.get("id")
        if isinstance(candidate_id, str) and candidate_id:
            id_counts[candidate_id] = id_counts.get(candidate_id, 0) + 1
    if cell_index is not None and cell_id:
        return AdapterResult(False, diagnostics=["select a cell by index OR id, not both"])
    if cell_id:
        matches = [i for i, cell in enumerate(cells)
                   if isinstance(cell, dict) and cast(dict[str, Any], cell).get("id") == cell_id]
        if len(matches) != 1:
            return AdapterResult(False, diagnostics=[
                f"cell id {cell_id!r} matched {len(matches)} cells; use a unique cell id or cell index"
            ])
        selected = matches
    elif cell_index is not None:
        if cell_index < 0 or cell_index >= len(cells):
            return AdapterResult(False, diagnostics=[f"cell index out of range: {cell_index}"])
        selected = [cell_index]
    else:
        if start_cell < 0:
            return AdapterResult(False, diagnostics=["start_cell must be zero or greater"])
        if max_cells < 1 or max_cells > 40:
            return AdapterResult(False, diagnostics=["max_cells must be between 1 and 40"])
        selected = list(range(start_cell, min(len(cells), start_cell + max_cells)))

    full_source = cell_index is not None or cell_id is not None
    metadata = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    kernel = metadata.get("kernelspec", {}) if isinstance(metadata.get("kernelspec"), dict) else {}
    language_info = metadata.get("language_info", {}) if isinstance(metadata.get("language_info"), dict) else {}
    language = language_info.get("name") or kernel.get("language") or "unknown"
    rows = [
        f"NOTEBOOK: {Path(path).name}",
        f"FORMAT: nbformat {doc.get('nbformat')}.{doc.get('nbformat_minor', 0)}",
        f"KERNEL_LANGUAGE: {language}",
        f"TOTAL_CELLS: {len(cells)}",
        f"SELECTED_CELLS: {len(selected)}",
        f"CELL_RANGE: {selected[0] if selected else start_cell}-{selected[-1] if selected else start_cell - 1} of {len(cells)}",
        f"READ_MODE: {'FULL_SOURCE' if full_source else 'CELL_INVENTORY_WITH_PREVIEWS'}",
        "CELL_ORDER: zero-based order in the original notebook",
        "CELL_BOUNDARIES: explicit markers below; never merge adjacent cells",
        "For complete cell text, call read_notebook again with that cell_id or cell_index.",
        "",
    ]
    for index in selected:
        cell = cast(dict, cells[index])
        source = _cell_source(cell)
        cell_meta = cell.get("metadata") if isinstance(cell.get("metadata"), dict) else {}
        source_end = f"<<<CELL_SOURCE_END_{index}>>>"
        while source_end in source:
            source_end += "_X"
        outputs = cell.get("outputs", []) if isinstance(cell.get("outputs"), list) else []
        output_types = [str(item.get("output_type", "unknown")) for item in outputs if isinstance(item, dict)]
        rows.extend([
            f"========== CELL {index} BEGIN ==========",
            f"CELL_INDEX: {index}",
            f"CELL_ID: {cell.get('id') or '(no id)'}",
            "CELL_SELECTOR_JSON: " + json.dumps(
                {"cell_id": cell["id"]}
                if isinstance(cell.get("id"), str) and cell.get("id") and id_counts.get(cell["id"]) == 1
                else {"cell_index": index},
                ensure_ascii=False, separators=(",", ":")
            ),
            f"CELL_TYPE: {cell.get('cell_type')}",
            f"EXECUTION_COUNT: {cell.get('execution_count')}",
            f"SOURCE_LENGTH: {len(source)} characters",
            f"SOURCE_TRUNCATED: {str(not full_source and len(source) > preview_chars).lower()}",
            f"SOURCE_MODE: {'FULL' if full_source else 'PREVIEW'}",
            f"OUTPUT_COUNT: {len(outputs)}",
            f"OUTPUT_TYPES: {', '.join(output_types) if output_types else '(none)'}",
            f"CELL_METADATA_JSON: {json.dumps(cell_meta, ensure_ascii=False, sort_keys=True)}",
            f"SOURCE_END_TOKEN: {source_end}",
            "SOURCE_BEGIN:",
        ])
        rows.append(source if full_source else source[:preview_chars])
        rows.extend([
            source_end,
            f"========== CELL {index} END ==========",
            "",
        ])
    cell_refs = []
    if full_source:
        for index in selected:
            cell = cast(dict, cells[index])
            cell_refs.append({
                "index": index,
                "id": cell.get("id") if isinstance(cell.get("id"), str)
                      and id_counts.get(cast(str, cell.get("id"))) == 1 else None,
                "source_sha256": _sha256(_cell_source(cell)),
            })
    return AdapterResult(True, output="\n".join(rows), data={
        "indices": selected, "total_cells": len(cells), "cell_refs": cell_refs,
    })


def replace_cell(path: Path, text: str, index: int | None, source: str,
                 cell_id: str | None = None, expected_source: str | None = None,
                 expected_source_sha256: str | None = None) -> AdapterResult:
    parsed = parse_notebook(path, text)
    if not parsed.ok:
        return parsed
    doc = cast(dict, deepcopy(parsed.data["document"]))
    if cell_id:
        matches = [i for i, cell in enumerate(doc["cells"])
                   if isinstance(cell, dict) and cast(dict[str, Any], cell).get("id") == cell_id]
        if len(matches) != 1:
            return AdapterResult(False, diagnostics=[
                f"cell id {cell_id!r} matched {len(matches)} cells; use a unique cell id or index"
            ])
        target = matches[0]
    elif index is not None:
        if isinstance(index, bool) or not isinstance(index, int):
            return AdapterResult(False, diagnostics=["cell_index must be a zero-based integer"])
        if index < 0 or index >= len(doc["cells"]):
            return AdapterResult(False, diagnostics=[f"cell index out of range: {index}"])
        target = index
    elif expected_source is not None:
        # Resolve an omitted selector only from an exact, unique source match.
        # Never guess "last cell" or choose among duplicate cells.
        matches = [i for i, cell in enumerate(doc["cells"])
                   if _cell_source(cell) == expected_source]
        if len(matches) != 1:
            return AdapterResult(False, diagnostics=[
                f"cell selector omitted and expected_source matched {len(matches)} cells; "
                "provide cell_id or cell_index explicitly"
            ])
        target = matches[0]
    else:
        return AdapterResult(False, diagnostics=[
            "a cell_id or cell_index is required; if omitted, exact expected_source must uniquely identify one cell"
        ])
    if expected_source is None and expected_source_sha256 is None:
        return AdapterResult(False, diagnostics=[
            "a complete-read source guard or read-receipt fingerprint is required before editing a notebook cell"
        ])
    current = _cell_source(doc["cells"][target])
    if expected_source_sha256 is not None:
        if (not isinstance(expected_source_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected_source_sha256)):
            return AdapterResult(False, diagnostics=["expected_source_sha256 must be a lowercase SHA-256 digest"])
        actual_digest = _sha256(current)
        if actual_digest != expected_source_sha256:
            return AdapterResult(False, diagnostics=[
                f"stale notebook cell {target}: the current cell source fingerprint does not match the read receipt; re-read this cell before editing"
            ])
    elif expected_source is not None and current != expected_source:
        return AdapterResult(False, diagnostics=[
            f"stale notebook cell {target}: cell source changed since it was read; re-read this cell before editing"
        ])
    cell = doc["cells"][target]
    # Keep the cell's own source form (nbformat list of lines, or one string).
    cell["source"] = _split_source(source) if isinstance(cell.get("source"), list) else source
    # A code edit invalidates its previous execution state. Keep all other
    # cell metadata and notebook-level metadata intact.
    if cell.get("cell_type") == "code":
        cell["execution_count"] = None
        cell["outputs"] = []
    try:
        rendered = _dump(doc, _detect_style(text))
    except (TypeError, ValueError) as exc:
        return AdapterResult(False, diagnostics=[f"cannot serialize notebook: {exc}"])
    return AdapterResult(True, data=rendered)


def _notebook_input_bootstrap(input_values: list[str]) -> str:
    """Install deterministic input() handling inside the disposable execution kernel.

    Assigning ``builtins.input`` once is NOT enough under ipykernel: before every cell it re-installs
    ``kernel.raw_input`` as ``builtins.input`` (``_forward_input``) and afterwards restores the original, so a patch made in
    a bootstrap cell is gone by the time the next cell runs and the user's ``input()`` raises StdinNotImplementedError
    (nbconvert has no stdin channel). The reliable hook is the kernel's own ``raw_input`` attribute, which ipykernel reads
    on every cell; a ``pre_run_cell`` event and the plain ``builtins.input`` assignment are belt and braces for other
    IPython front ends and for running this bootstrap outside a kernel.
    """
    # A Python literal, not JSON: JSON escapes characters outside the basic plane as surrogate pairs, which Python
    # source reads back as two lone surrogates. ascii() uses \U0001xxxx escapes that round-trip exactly.
    encoded = ascii([str(value) for value in input_values])
    return (
        "import builtins as __nsoh_builtins\n"
        f"__nsoh_input_values = {encoded}\n"
        "def __nsoh_input(prompt=''):\n"
        "    if prompt:\n"
        "        print(prompt, end='')\n"
        "    if not __nsoh_input_values:\n"
        "        raise RuntimeError('NSOH_INPUT_REQUIRED: provide one input_values entry per input() call in execution order')\n"
        "    return __nsoh_input_values.pop(0)\n"
        "__nsoh_builtins.input = __nsoh_input\n"
        "try:\n"
        "    get_ipython().kernel.raw_input = lambda prompt='': __nsoh_input(prompt)\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    get_ipython().events.register('pre_run_cell', lambda *a, **k: setattr(__nsoh_builtins, 'input', __nsoh_input))\n"
        "except Exception:\n"
        "    pass\n"
    )


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _execute_notebook_live(path: Path, cwd: Path, timeout: int, input_handler, output_limit: int) -> AdapterResult:
    """Execute with nbclient and service real Jupyter stdin-channel requests."""
    try:
        import asyncio
        from asyncio import FIRST_COMPLETED

        nbformat = cast(Any, importlib.import_module("nbformat"))
        client_module = cast(Any, importlib.import_module("nbclient.client"))
        exceptions_module = cast(Any, importlib.import_module("nbclient.exceptions"))
        util_module = cast(Any, importlib.import_module("nbclient.util"))
        NotebookClient = client_module.NotebookClient
        CellExecutionComplete = exceptions_module.CellExecutionComplete
        ensure_async = util_module.ensure_async
    except ImportError as exc:
        return AdapterResult(False, "NOT RUN - live notebook input requires nbclient and nbformat",
                             diagnostics=[str(exc)])

    class InteractiveNotebookClient(NotebookClient):
        async def async_start_new_kernel_client(self):
            client = await super().async_start_new_kernel_client()
            client.allow_stdin = True
            return client

        async def _async_poll_output_msg(self, parent_msg_id, cell, cell_index):
            assert self.kc is not None
            iopub_task = asyncio.create_task(ensure_async(self.kc.get_iopub_msg(timeout=None)))
            stdin_task = asyncio.create_task(ensure_async(self.kc.get_stdin_msg(timeout=None)))
            try:
                while True:
                    done, _ = await asyncio.wait((iopub_task, stdin_task), return_when=FIRST_COMPLETED)
                    if stdin_task in done:
                        msg = stdin_task.result()
                        if (msg.get("msg_type") == "input_request"
                                and msg.get("parent_header", {}).get("msg_id") == parent_msg_id):
                            content = msg.get("content", {})
                            prompt = str(content.get("prompt", ""))
                            secret = bool(content.get("password", False))
                            answer = input_handler(prompt, secret=secret)
                            if answer is None:
                                raise RuntimeError(f"NSOH_INPUT_CANCELLED: {prompt}")
                            self.kc.input(str(answer))
                        stdin_task = asyncio.create_task(ensure_async(self.kc.get_stdin_msg(timeout=None)))
                    if iopub_task in done:
                        msg = iopub_task.result()
                        if msg.get("parent_header", {}).get("msg_id") == parent_msg_id:
                            try:
                                self.process_message(msg, cell, cell_index)
                            except CellExecutionComplete:
                                return
                        iopub_task = asyncio.create_task(ensure_async(self.kc.get_iopub_msg(timeout=None)))
            finally:
                for task in (iopub_task, stdin_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(iopub_task, stdin_task, return_exceptions=True)

    # Secret (password) answers must never come back in results; ordinary answers are part of the run's output.
    secrets: list[str] = []
    user_handler = input_handler

    def handler(prompt, secret=False):
        answer = user_handler(prompt, secret=secret)
        if secret and answer is not None:
            secrets.append(str(answer))
        return answer

    input_handler = handler

    # The kernel runs in the notebook's own directory so relative data paths and sibling imports work.
    kernel_dir = str(path.parent)
    try:
        notebook = nbformat.read(path, as_version=4)
        client = InteractiveNotebookClient(
            notebook, timeout=max(1, min(timeout, 3600)),
            resources={"metadata": {"path": kernel_dir}}, allow_errors=False,
        )
        executed = client.execute(cwd=kernel_dir)
        document = json.loads(nbformat.writes(executed))
        summary = _redact(_summarize_outputs(document), secrets)
        return AdapterResult(True, "PASSED - notebook executed with live input support\n" + summary[:output_limit],
                             data=_sanitized_json(document, secrets))
    except Exception as exc:
        detail = _redact(f"{type(exc).__name__}: {exc}", secrets)
        if "NSOH_INPUT_CANCELLED:" in detail:
            return AdapterResult(False, "NOT RUN - notebook execution cancelled while waiting for input",
                                 diagnostics=[detail])
        partial = None
        summary = ""
        try:
            if "client" in locals():
                document = json.loads(nbformat.writes(client.nb))
                summary = _redact(_summarize_outputs(document), secrets)
                partial = _sanitized_json(document, secrets)
        except Exception:
            pass
        return AdapterResult(False, ("FAILED - live notebook execution failed"
                                     + ("\n" + summary if summary else ""))[:output_limit],
                             diagnostics=[detail[:output_limit]], data=partial)


_CELL_OUTPUT_CAP = 2_000


def _is_internal(cell) -> bool:
    meta = cell.get("metadata") if isinstance(cell, dict) else None
    tags = meta.get("tags") if isinstance(meta, dict) else None
    return isinstance(tags, list) and "nsoh-internal" in tags


def _joined(value) -> str:
    return "".join(str(part) for part in value) if isinstance(value, list) else str(value or "")


def _summarize_outputs(document: dict, cap: int = _CELL_OUTPUT_CAP) -> str:
    """Readable text of every executed cell's stream output, results and errors (NSOH's helper cell excluded)."""
    cells = [c for c in (document.get("cells") or []) if isinstance(c, dict) and not _is_internal(c)]
    rows = []
    for index, cell in enumerate(cells):
        if cell.get("cell_type") != "code":
            continue
        parts = []
        for out in cell.get("outputs") or []:
            if not isinstance(out, dict):
                continue
            kind = out.get("output_type")
            if kind == "stream":
                parts.append(_joined(out.get("text")))
            elif kind in ("execute_result", "display_data"):
                data_value = out.get("data")
                data = data_value if isinstance(data_value, dict) else {}
                text_plain = data.get("text/plain")
                if text_plain is not None:
                    parts.append(_joined(text_plain) + "\n")
                elif data:
                    parts.append(f"[{', '.join(sorted(data))}]\n")
            elif kind == "error":
                trace = "\n".join(_ANSI.sub("", str(line)) for line in out.get("traceback") or [])
                parts.append(f"{out.get('ename', 'Error')}: {out.get('evalue', '')}\n" + (trace + "\n" if trace else ""))
        if not parts:
            continue
        text = "".join(parts).rstrip("\n")
        if len(text) > cap:
            text = text[:cap] + f"\n...[{len(text) - cap} more characters of cell output truncated]"
        label = f"cell {index}" + (f" (id {cell['id']})" if isinstance(cell.get("id"), str) else "")
        rows.append(f"--- output of {label} ---\n{text}")
    return "\n".join(rows) if rows else "(no cell output)"


def _redact(text: str, values) -> str:
    """Remove supplied input values from text that goes back to the model or into stored results. Values shorter
    than three characters are left alone: replacing every '1' or 'y' would destroy the output itself."""
    for value in sorted({v for v in values or [] if isinstance(v, str) and len(v) >= 3}, key=len, reverse=True):
        text = text.replace(value, "[input value]")
    return text


def _sanitized_json(document: dict, values) -> str:
    """The executed notebook as valid JSON, without NSOH's helper cell or supplied input values."""
    clean = dict(document)
    clean["cells"] = [c for c in (document.get("cells") or []) if not _is_internal(c)]
    return _redact(json.dumps(clean, ensure_ascii=False, indent=1), values)


def _kernel_language(document) -> str:
    metadata = document.get("metadata") if isinstance(document, dict) else None
    metadata_dict = metadata if isinstance(metadata, dict) else {}
    kernel_value = metadata_dict.get("kernelspec")
    kernel = kernel_value if isinstance(kernel_value, dict) else {}
    info_value = metadata_dict.get("language_info")
    info = info_value if isinstance(info_value, dict) else {}
    # A notebook without any kernel metadata runs in the default (Python) kernel.
    return str(kernel.get("language") or info.get("name") or "python").strip().lower()


def _inject_notebook_input_handler(notebook_path: Path, input_values: list[str], document: dict | None = None) -> None:
    """Write the notebook with an NSOH-only bootstrap cell to the temporary execution copy at `notebook_path`."""
    if document is None:
        document = json.loads(notebook_path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or not isinstance(document.get("cells"), list):
        raise ValueError("notebook must contain a cells array")
    document = dict(document, cells=list(document["cells"]))
    used_ids = {
        cell.get("id") for cell in document["cells"]
        if isinstance(cell, dict) and isinstance(cell.get("id"), str)
    }
    cell_id = uuid.uuid4().hex[:12]
    while cell_id in used_ids:
        cell_id = uuid.uuid4().hex[:12]
    helper = {
        "cell_type": "code",
        "execution_count": None,
        "id": cell_id,
        "metadata": {"tags": ["nsoh-internal"]},
        "outputs": [],
        "source": _notebook_input_bootstrap(input_values),
    }
    if not _supports_cell_ids(document):
        del helper["id"]
    document["cells"].insert(0, helper)
    notebook_path.write_text(json.dumps(document, ensure_ascii=False, indent=1) + "\n",
                             encoding="utf-8")


def execute_notebook(path: Path, cwd: Path | None = None, timeout: int = 600,
                     output_limit: int = 20_000,
                     input_values: list[str] | None = None, input_handler=None) -> AdapterResult:
    path = Path(path).resolve()
    cwd = (cwd or path.parent).resolve()
    if not path.is_file():
        return AdapterResult(False, "NOT RUN - notebook does not exist",
                             diagnostics=[str(path)])
    if input_handler is not None:
        missing_live = [name for name in ("nbclient", "nbformat", "ipykernel", "jupyter_client")
                        if importlib.util.find_spec(name) is None]
        if missing_live:
            return AdapterResult(False, "NOT RUN - live Jupyter input dependencies are missing",
                                 diagnostics=["Missing modules: " + ", ".join(missing_live),
                                               f'Install with: "{sys.executable}" -m pip install ".[notebook]"'])
        return _execute_notebook_live(path, cwd, timeout, input_handler, output_limit)
    if input_values is None:
        input_values = []
    if (not isinstance(input_values, list) or len(input_values) > 100
            or any(not isinstance(value, str) or len(value) > 4096 for value in input_values)):
        return AdapterResult(False, "NOT RUN - input_values must be an array of at most 100 strings (4096 characters each)")
    # Resolve Jupyter through the interpreter running NSOH. On Windows, the
    # console-script shim may be absent from PATH even when the package is
    # installed in the active virtual environment.
    missing = [
        name for name in ("jupyter_core", "nbconvert")
        if importlib.util.find_spec(name) is None
    ]
    if missing:
        return AdapterResult(
            False,
            "NOT RUN - Jupyter notebook execution dependencies are missing from NSOH's active Python environment",
            diagnostics=[
                f"Active interpreter: {sys.executable}",
                f"Missing Jupyter runtime modules: {', '.join(missing)}",
                f"Install notebook execution support with: \"{sys.executable}\" -m pip install \".[notebook]\"",
                f"For Python notebooks, register this interpreter as a kernel with: \"{sys.executable}\" -m ipykernel install --user --name python3 --display-name \"Python 3\"",
            ],
        )
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return AdapterResult(False, "FAILED - cannot prepare notebook for execution", diagnostics=[str(exc)])
    language = _kernel_language(document)
    if input_values and not language.startswith("python"):
        return AdapterResult(False, f"NOT RUN - scripted input_values are supported only for Python kernels "
                                    f"(this notebook's kernel language is {language!r})",
                             diagnostics=["Run without input_values, or answer input prompts interactively."])
    # The kernel must run in the notebook's own directory (relative data files, sibling imports). nbconvert runs a
    # notebook in the directory that contains it, so the executed input is either the original notebook or, when a
    # helper cell is needed, a hidden copy next to it. The executed result goes to a hidden directory and is removed.
    with tempfile.TemporaryDirectory(prefix=".nsoh-notebook-", dir=str(cwd)) as td:
        out = Path(td)
        source = path
        if input_values:
            source = path.parent / f".nsoh-notebook-{uuid.uuid4().hex[:12]}-{path.name}"
        try:
            if source != path:
                try:
                    _inject_notebook_input_handler(source, input_values, document)
                except (OSError, ValueError) as exc:
                    return AdapterResult(False, "FAILED - cannot prepare notebook for execution",
                                         diagnostics=[str(exc)])
            command_parts = [
                sys.executable, "-c", "from jupyter_core.command import main; main()", "nbconvert", "--to", "notebook", "--execute",
                "--output", "executed.ipynb", "--output-dir", str(out),
                f"--ExecutePreprocessor.timeout={max(1, min(timeout, 3600))}",
                str(source),
            ]
            jupyter_config = out / "jupyter-config"
            jupyter_config.mkdir()
            proc = run_shell(command_parts, cwd, timeout + 10,
                             env={"JUPYTER_CONFIG_DIR": str(jupyter_config)})
        finally:
            if source != path:
                try:
                    source.unlink()
                except OSError:
                    pass
        text = _redact(_ANSI.sub("", proc.output or "").strip(), input_values)
        if proc.timed_out:
            return AdapterResult(False, "NOT RUN - notebook execution timed out",
                                 diagnostics=[text or "timeout"])
        if proc.rc != 0:
            if ("NSOH_INPUT_REQUIRED:" in text or "StdinNotImplementedError" in text
                    or "raw_input was called" in text):
                return AdapterResult(
                    False,
                    "NOT RUN - notebook needs input() values before execution can continue\n" + text[:output_limit],
                    diagnostics=[
                        "Pass input_values as strings in the order the notebook asks for them.",
                        "Example: execute_notebook(path='Class 1.ipynb', input_values=['303'])",
                        "Input values are supplied only to the temporary execution copy; the original notebook is unchanged.",
                    ],
                )
            return AdapterResult(False, ("NOT RUN - notebook execution failed"
                                         if "NoSuchKernel" in text or "Kernel not found" in text
                                         else f"FAILED - notebook execution exited {proc.rc}"),
                                 diagnostics=[text[:output_limit]])
        executed = out / "executed.ipynb"
        try:
            result_doc = json.loads(executed.read_text(encoding="utf-8")) if executed.exists() else None
        except (OSError, ValueError):
            result_doc = None
        if not isinstance(result_doc, dict):
            return AdapterResult(True, "PASSED - notebook executed\n" + (text[:output_limit] or "(no executed notebook was written)"))
        summary = _redact(_summarize_outputs(result_doc), input_values)
        return AdapterResult(True, ("PASSED - notebook executed\n" + summary)[:output_limit],
                             data=_sanitized_json(result_doc, input_values))


class NotebookAdapter(LanguageAdapter):
    language = "jupyter"
    extensions = (".ipynb",)

    def capabilities(self) -> dict[str, bool]:
        return {"parse": True, "symbols": True, "diagnostics": True,
                "format": False, "execute": (
                    importlib.util.find_spec("jupyter_core") is not None
                    and importlib.util.find_spec("nbconvert") is not None
                ),
                "edit": True, "notebook": True}

    def parse(self, path: Path, text: str) -> AdapterResult:
        return parse_notebook(path, text)

    def diagnostics(self, path: Path, text: str) -> AdapterResult:
        return parse_notebook(path, text)

    def execute(self, path: Path, cwd: Path, timeout: int = 120, input_handler=None,
                input_values: list[str] | None = None) -> AdapterResult:
        return execute_notebook(path, cwd, timeout, input_values=input_values,
                                input_handler=input_handler)

    def edit(self, path: Path, operation: dict) -> AdapterResult:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            return AdapterResult(False, diagnostics=[f"cannot read notebook for editing: {exc}"])
        return self.edit_from_text(path, text, operation)

    def edit_from_text(self, path: Path, text: str, operation: dict) -> AdapterResult:
        """Edit the exact notebook snapshot supplied by the caller, avoiding a second disk read."""
        try:
            raw_index = operation.get("cell_index")
            if raw_index is not None and (isinstance(raw_index, bool) or not isinstance(raw_index, int)):
                return AdapterResult(False, diagnostics=["cell_index must be a zero-based integer"])
            index = raw_index
            cell_id = operation.get("cell_id")
            source = operation["source"]
            expected_source = operation.get("expected_source")
            expected_source_sha256 = operation.get("expected_source_sha256")
            if not isinstance(source, str):
                return AdapterResult(False, diagnostics=["cell source must be a string"])
            if expected_source is not None and not isinstance(expected_source, str):
                return AdapterResult(False, diagnostics=["expected cell source must be a string"])
            if expected_source_sha256 is not None and not isinstance(expected_source_sha256, str):
                return AdapterResult(False, diagnostics=["expected_source_sha256 must be a string"])
            if expected_source is not None and expected_source_sha256 is not None:
                return AdapterResult(False, diagnostics=["provide a read receipt fingerprint, not both source guards"])
            if index is not None and cell_id:
                return AdapterResult(False, diagnostics=["select a cell by index OR id, not both"])
        except (KeyError, TypeError, ValueError) as exc:
            return AdapterResult(False, diagnostics=[f"invalid notebook edit: {exc}"])
        return replace_cell(Path(path), text, index, source, cell_id,
                            expected_source, expected_source_sha256)

    def symbols(self, path: Path, text: str) -> list[SymbolMetadata]:
        parsed = parse_notebook(path, text)
        if not parsed.ok:
            return []
        out = []
        for cell in cast(list[Any], parsed.data["summary"]):
            if not isinstance(cell, dict):
                continue
            if cast(dict[str, Any], cell)["cell_type"] != "code":
                continue
            cell = cast(dict, cell)
            out.append(SymbolMetadata(f"cell:{cell['index']}", "notebook-cell",
                                      str(path), cell["index"] + 1, cell["index"] + 1,
                                      metadata={"id": cell["id"], "execution_count": cell["execution_count"]}))
        return out
