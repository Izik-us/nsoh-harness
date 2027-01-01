import json
from pathlib import Path
from types import SimpleNamespace

import nsoh.tools.builtin as builtin_tools
from nsoh.adapters.notebook import (
    build_notebook,
    execute_notebook,
    insert_notebook_cell,
    parse_notebook,
    render_notebook,
    replace_cell,
)
from nsoh.adapters.polyglot import (
    CAdapter,
    CppAdapter,
    JavaScriptAdapter,
    MatlabAdapter,
    TypeScriptAdapter,
)
from nsoh.adapters.registry import default_adapters, detect_adapter
from nsoh.core.session import Session
from nsoh.core.workspace import Workspace
from nsoh.index.store import Index, index_counts
from nsoh.llm.client import ScriptedLLM
from nsoh.reasoning.got import ThoughtGraph
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext, ToolResult
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions


def test_python_adapter_detects_and_extracts_symbols(tmp_path):
    adapter = detect_adapter(tmp_path / "pkg" / "core.py")
    assert adapter is not None
    source = "class Calculator:\n    def total(self, xs):\n        return sum(xs)\n"
    result = adapter.parse(tmp_path / "pkg" / "core.py", source)
    assert result.ok
    assert [(s.name, s.kind) for s in result.symbols] == [
        ("Calculator", "class"),
        ("total", "method"),
    ]


def test_python_adapter_reports_syntax_diagnostic(tmp_path):
    adapter = detect_adapter("broken.py")
    result = adapter.diagnostics(tmp_path / "broken.py", "def broken(:\n")
    assert not result.ok and result.diagnostics


def test_notebook_parsing_and_cell_edit_preserve_metadata(tmp_path):
    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"kernelspec": {"name": "python3"}},
        "cells": [
            {"id": "intro", "cell_type": "markdown", "metadata": {}, "source": ["# Test"]},
            {"id": "code", "cell_type": "code", "metadata": {"tags": ["kept"]},
             "execution_count": 3, "source": ["x = 1"], "outputs": [{"name": "stdout", "output_type": "stream", "text": ["1"]}]},
        ],
    }
    text = json.dumps(notebook)
    notebook_path = tmp_path / "demo.ipynb"
    notebook_path.write_text(text, encoding="utf-8")
    parsed = parse_notebook(notebook_path, text)
    assert parsed.ok
    assert parsed.data["summary"][1]["execution_count"] == 3
    edited = replace_cell(notebook_path, text, 1, "x = 2", expected_source="x = 1")
    assert edited.ok
    adapter = detect_adapter(notebook_path)
    unguarded = adapter.edit(notebook_path, {"cell_index": 1, "source": "x = 3"})
    assert not unguarded.ok and "source guard" in " ".join(unguarded.diagnostics)
    adapter_edit = adapter.edit(notebook_path, {
        "cell_index": 1, "source": "x = 3", "expected_source": "x = 1"
    })
    assert adapter_edit.ok
    assert json.loads(adapter_edit.data)["cells"][1]["source"] == ["x = 3"]   # list form kept (fixes.md 9.4)
    saved = json.loads(edited.data)
    assert saved["metadata"]["kernelspec"]["name"] == "python3"
    assert saved["cells"][1]["metadata"]["tags"] == ["kept"]
    assert saved["cells"][1]["source"] == ["x = 2"]   # list form kept (fixes.md 9.4)
    assert saved["cells"][1]["execution_count"] is None
    assert saved["cells"][1]["outputs"] == []


def test_malformed_notebook_is_rejected(tmp_path):
    result = parse_notebook(tmp_path / "broken.ipynb", '{"nbformat": 4}')
    assert not result.ok and result.diagnostics


class _Session:
    step_no = 3


class _Ws:
    pass


def test_typed_graph_tools_use_canonical_state(monkeypatch):
    got = ThoughtGraph("fix")
    ctx = ToolContext(_Ws(), None, None, got=got, session=_Session())
    reg = default_registry()
    add = reg.call("graph_add_node", {"kind": "hypothesis", "text": "first hypothesis"}, ctx)
    assert add.ok
    hyp = next(node for node in got.nodes.values() if node.kind == "hypothesis")
    evidence = reg.call("graph_attach_evidence", {"id": hyp.id, "stance": "supports", "text": "seen", "source": 2}, ctx)
    assert evidence.ok
    state = reg.call("graph_get_node", {"id": hyp.id}, ctx)
    assert state.ok and hyp.id in state.output
    status = reg.call("graph_update_status", {"id": hyp.id, "status": "supported"}, ctx)
    assert status.ok and got.nodes[hyp.id].status == "supported"


def test_typed_graph_tool_rejects_bad_node():
    got = ThoughtGraph("fix")
    ctx = ToolContext(_Ws(), None, None, got=got, session=_Session())
    reg = default_registry()
    evidence = reg.call("graph_attach_evidence",
                        {"id": "g1", "stance": "supports", "text": "wrong target", "source": 1}, ctx)
    assert not evidence.ok


def test_language_adapters_support_js_ts_c_cpp_matlab(tmp_path):
    for name, source in (
        ("app.js", "export function total(xs) { return xs.length; }\nclass Worker {}"),
        ("app.ts", "export interface Config { width: number }\nexport function calc(x: number): number { return x }"),
        ("main.c", "int add(int a, int b) { return a + b; }"),
        ("main.cpp", "class Engine { public: int run(); };"),
        ("script.m", "function y = twice(x)\ny = x * 2;\nend"),
    ):
        adapter = detect_adapter(name)
        assert adapter is not None
        result = adapter.parse(tmp_path / name, source)
        assert result.ok
        assert result.symbols


def test_notebook_execution_reports_missing_kernel(tmp_path, monkeypatch):
    notebook = tmp_path / "demo.ipynb"
    notebook.write_text(json.dumps({
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"kernelspec": {"name": "missing-python"}},
        "cells": [{"id": "code", "cell_type": "code", "metadata": {},
                   "source": "print('hello')", "execution_count": None, "outputs": []}],
    }))
    monkeypatch.setattr("nsoh.adapters.notebook.importlib.util.find_spec", lambda _name: None)
    result = execute_notebook(notebook, timeout=10)
    assert not result.ok
    assert "NOT RUN" in result.output
    diagnostics = "\n".join(result.diagnostics)
    assert "Jupyter" in diagnostics
    assert "pip install" in diagnostics
    assert "ipykernel install" in diagnostics


def test_notebook_execution_uses_active_python_module_on_windows(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    notebook = tmp_path / "demo.ipynb"
    notebook.write_text(json.dumps({
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [],
    }))
    calls = []
    monkeypatch.setattr(
        "nsoh.adapters.notebook.importlib.util.find_spec",
        lambda _name: object(),
    )

    def fake_run_shell(command, cwd, timeout, env=None):
        calls.append((command, cwd, timeout, env))
        return SimpleNamespace(output="simulated nbconvert failure", rc=1,
                               timed_out=False, secs=0.1)

    monkeypatch.setattr("nsoh.adapters.notebook.run_shell", fake_run_shell)
    result = execute_notebook(notebook, timeout=10)
    assert not result.ok
    assert calls
    command = calls[0][0]
    assert command[0] == sys.executable
    assert command[2] == "from jupyter_core.command import main; main()"
    assert "nbconvert" in command
    assert calls[0][3]["JUPYTER_CONFIG_DIR"].endswith("jupyter-config")


def test_execute_notebook_tool_does_not_duplicate_not_run_prefix(tmp_path, monkeypatch):
    notebook = tmp_path / "demo.ipynb"
    notebook.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        "nsoh.adapters.notebook.execute_notebook",
        lambda *_args, **_kwargs: SimpleNamespace(
            ok=False, output="NOT RUN - Jupyter is unavailable",
            diagnostics=["Jupyter runtime missing"],
        ),
    )
    ctx = SimpleNamespace(
        ws=SimpleNamespace(sb=SimpleNamespace(path=tmp_path)),
        perms=SimpleNamespace(authorize=lambda *_args: (True, "approved")),
    )
    result = builtin_tools.execute_notebook_tool({"path": "demo.ipynb"}, ctx)
    assert not result.ok
    assert result.output.count("NOT RUN") == 1


def test_notebook_adapter_reports_kernel_capability():
    adapter = detect_adapter("demo.ipynb")
    assert adapter is not None
    assert adapter.language == "jupyter"
    assert adapter.capabilities()["notebook"]


def test_isolation_status_is_explicit(monkeypatch):
    from nsoh.utilities.isolation import capability
    cap = capability()
    assert cap.mode in {"job-object", "bwrap", "firejail", "sandbox-exec", "policy-only"}
    assert isinstance(cap.available, bool)
    assert cap.description


def test_index_discovers_non_python_adapter_symbols(tmp_path):
    (tmp_path / "app.js").write_text("import { helper } from './util';\nexport function total(xs) { return helper(xs.length); }\n")
    (tmp_path / "util.js").write_text("export function helper(x) { return x; }\n")
    (tmp_path / "main.c").write_text("int add(int a, int b) { return a + b; }\n")
    (tmp_path / "script.m").write_text("function y = twice(x)\ny = x * 2;\nend\n")
    (tmp_path / "app.ts").write_text("export interface Config { width: number }\nexport function calc(x: number): number { return x }\n")
    (tmp_path / "engine.cpp").write_text("class Engine { public: int run(); };\n")
    (tmp_path / "demo.ipynb").write_text(json.dumps({
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [{"id": "c1", "cell_type": "code", "metadata": {},
                   "source": "x = 1", "execution_count": None, "outputs": []}],
    }))
    index = Index(tmp_path, tmp_path / ".nsoh-index.db")
    try:
        stats = index.update()
        assert stats["language_files"] == 7
        assert stats["language_symbols"] >= 7
        edge = next(edge for edge in index.language_dependencies if edge["source"] == "app.js")
        assert edge["target"] == "util.js"
        assert edge["confidence"] == "heuristic"
        assert {index.language_files[p]["language"] for p in index.language_files} == {
            "javascript", "typescript", "c", "cpp", "matlab", "jupyter"
        }
        assert any(s.name == "total" for s in index.language_symbols["app.js"])
    finally:
        index.close()


def test_generic_h_header_uses_cpp_detection_and_catalog(tmp_path):
    header = tmp_path / "api.h"
    header.write_text(
        "#pragma once\nclass ApiHeader { public: int cppVisible(int x); };\n",
        encoding="utf-8",
    )
    adapter = detect_adapter(header)
    assert adapter is not None
    assert adapter.language == "cpp"
    result = adapter.parse(header, header.read_text(encoding="utf-8"))
    assert any(symbol.name == "ApiHeader" and symbol.kind == "class"
               for symbol in result.symbols)
    index = Index(tmp_path, tmp_path / ".nsoh-index.db")
    try:
        index.update()
        assert index.language_files["api.h"]["language"] == "cpp"
        assert any(symbol.name == "ApiHeader" and symbol.kind == "class"
                   for symbol in index.language_symbols["api.h"])
        assert "api.h::ApiHeader" in index.symbol_catalog
    finally:
        index.close()


def test_index_counts_include_adapter_files_and_symbols():
    assert index_counts({
        "files": 2, "symbols": 5,
        "language_files": 3, "language_symbols": 7,
    }) == (5, 12)


def test_c_and_cpp_format_capability_matches_implemented_formatter(monkeypatch, tmp_path):
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which",
                        lambda name: "/usr/bin/clang-format" if name == "clang-format" else None)
    def fake_run(args, **kwargs):
        return SimpleNamespace(returncode=0, stdout="int main() {}\n", stderr="")
    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    for adapter in (CAdapter(), CppAdapter()):
        assert adapter.capabilities()["format"] is True
        result = adapter.format(tmp_path / "main.c", "int main(){}")
        assert result.ok and result.output == "int main() {}\n"


def test_matlab_diagnostics_validate_proposed_text_not_stale_file(monkeypatch, tmp_path):
    original = tmp_path / "script.m"
    original.write_text("this is stale invalid content")
    observed = {}
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which",
                        lambda name: "/usr/bin/matlab" if name == "matlab" else None)
    def fake_run(args, **kwargs):
        candidate = Path(args[-1].split("checkcode('", 1)[1].rsplit("')", 1)[0])
        observed["source"] = candidate.read_text(encoding="utf-8")
        observed["path"] = candidate
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")
    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    result = MatlabAdapter().diagnostics(original, "function y = good(x)\ny = x;\nend")
    assert result.ok
    assert "function y = good" in observed["source"]
    assert observed["path"] != original


def test_polyglot_tools_are_registered_and_execution_is_permission_gated(tmp_path, monkeypatch):
    from nsoh.tools.registry import ToolContext
    source = tmp_path / "app.js"
    source.write_text("console.log('must not run')")
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which",
                        lambda name: "/usr/bin/node" if name == "node" else None)

    class Deny:
        def authorize(self, *args):
            return False, "test denial"

    ws = SimpleNamespace(
        sb=SimpleNamespace(path=tmp_path),
        con=SimpleNamespace(sensitive_excludes=()),
        index=SimpleNamespace(adapters=default_adapters()),
    )
    ctx = ToolContext(ws, None, None, perms=Deny())
    registry = default_registry()
    for name in ("language_symbols", "language_dependencies", "language_diagnostics", "format_language", "execute_language", "edit_notebook_cell"):
        assert name in registry.tools
    assert registry.tools["execute_language"].readonly is False
    result = registry.call("execute_language", {"path": "app.js"}, ctx)
    assert not result.ok
    assert "test denial" in result.output


def test_adapters_do_not_advertise_unimplemented_edit_methods(monkeypatch):
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which", lambda _name: None)
    for adapter in default_adapters():
        assert adapter.capabilities()["edit"] is (adapter.language == "jupyter")


def test_octave_is_not_advertised_as_static_matlab_diagnostics(monkeypatch):
    monkeypatch.setattr("nsoh.adapters.polyglot.shutil.which",
                        lambda name: "/usr/bin/octave" if name == "octave" else None)
    adapter = MatlabAdapter()
    assert adapter.capabilities()["execute"] is True
    assert adapter.capabilities()["diagnostics"] is False
    result = adapter.diagnostics(Path("script.m"), "disp('this must not execute')")
    assert not result.ok
    assert "source() executes code" in " ".join(result.diagnostics)


def test_notebook_renderer_preserves_explicit_boundaries_and_full_cell_source(tmp_path):
    long_source = "value = 1\n" + "value += 1\n" * 90
    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"kernelspec": {"language": "python", "name": "python3"}},
        "cells": [
            {"id": "intro", "cell_type": "markdown", "metadata": {},
             "source": ["# Experiment\n", "Keep this separate."]},
            {"id": "calculation", "cell_type": "code", "metadata": {"tags": ["important"]},
             "source": long_source, "execution_count": 2, "outputs": []},
        ],
    }
    path = tmp_path / "experiment.ipynb"
    text = json.dumps(notebook)
    path.write_text(text, encoding="utf-8")

    parsed = parse_notebook(path, text)
    assert parsed.ok
    assert parsed.data["summary"][1]["source_length"] == len(long_source)
    rendered = render_notebook(path, text)
    assert rendered.ok
    assert "========== CELL 0 BEGIN ==========" in rendered.output
    assert "========== CELL 0 END ==========" in rendered.output
    assert "========== CELL 1 BEGIN ==========" in rendered.output
    assert "========== CELL 1 END ==========" in rendered.output
    assert "CELL_INDEX: 0" in rendered.output
    assert "CELL_INDEX: 1" in rendered.output
    assert 'CELL_SELECTOR_JSON: {"cell_id":"intro"}' in rendered.output
    assert 'CELL_SELECTOR_JSON: {"cell_id":"calculation"}' in rendered.output
    assert "CELL_ID: intro" in rendered.output
    assert "CELL_ID: calculation" in rendered.output
    assert "SOURCE_END_TOKEN: <<<CELL_SOURCE_END_0>>>" in rendered.output
    assert "SOURCE_END_TOKEN: <<<CELL_SOURCE_END_1>>>" in rendered.output
    assert "CELL_TYPE: markdown" in rendered.output
    assert "CELL_TYPE: code" in rendered.output
    assert "READ_MODE: CELL_INVENTORY_WITH_PREVIEWS" in rendered.output
    assert "SOURCE_TRUNCATED: true" in rendered.output
    assert long_source not in rendered.output

    full_cell = render_notebook(path, text, cell_id="calculation")
    assert full_cell.ok and "READ_MODE: FULL_SOURCE" in full_cell.output
    assert long_source in full_cell.output

    page = render_notebook(path, text, start_cell=1, max_cells=1)
    assert page.ok and "CELL_RANGE: 1-1 of 2" in page.output

    # Notebooks without stable cell IDs still expose a directly usable index selector.
    legacy = {"nbformat": 4, "nbformat_minor": 0, "metadata": {}, "cells": [
        {"cell_type": "code", "metadata": {}, "source": "legacy = True",
         "execution_count": None, "outputs": []}
    ]}
    legacy_text = json.dumps(legacy)
    legacy_view = render_notebook(path, legacy_text)
    assert legacy_view.ok
    assert "CELL_INDEX: 0" in legacy_view.output
    assert 'CELL_SELECTOR_JSON: {"cell_index":0}' in legacy_view.output


def test_notebook_cell_edit_supports_stable_id_and_expected_source(tmp_path):
    notebook = {
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [
            {"id": "target-cell", "cell_type": "code", "metadata": {},
             "source": "x = 1", "execution_count": 1, "outputs": []},
            {"id": "other-cell", "cell_type": "markdown", "metadata": {},
             "source": "Leave me unchanged."},
        ],
    }
    path = tmp_path / "stable.ipynb"
    text = json.dumps(notebook)
    path.write_text(text, encoding="utf-8")
    adapter = detect_adapter(path)
    result = adapter.edit(path, {
        "cell_id": "target-cell", "source": "x = 2", "expected_source": "x = 1"
    })
    assert result.ok
    updated = json.loads(result.data)
    assert updated["cells"][0]["source"] == "x = 2"
    assert updated["cells"][1]["source"] == "Leave me unchanged."

    path.write_text(result.data, encoding="utf-8")
    stale = adapter.edit(path, {
        "cell_id": "target-cell", "source": "x = 3", "expected_source": "x = 1"
    })
    assert not stale.ok
    assert "changed since it was read" in " ".join(stale.diagnostics)


def test_notebook_edit_resolves_omitted_selector_only_from_unique_exact_source(tmp_path):
    notebook = {
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [
            {"id": "first", "cell_type": "code", "metadata": {},
             "source": "x = 1", "execution_count": None, "outputs": []},
            {"id": "second", "cell_type": "code", "metadata": {},
             "source": "y = 2", "execution_count": None, "outputs": []},
        ],
    }
    path = tmp_path / "resolve.ipynb"
    text = json.dumps(notebook)

    # Missing selector is recoverable when exact source identifies one cell.
    result = replace_cell(path, text, None, "y = 3",
                          cell_id=None, expected_source="y = 2")
    assert result.ok
    updated = json.loads(result.data)
    assert updated["cells"][0]["source"] == "x = 1"
    assert updated["cells"][1]["source"] == "y = 3"

    # Duplicate source is ambiguous and must never select an arbitrary cell.
    duplicate = json.loads(text)
    duplicate["cells"][1]["source"] = "x = 1"
    ambiguous = replace_cell(path, json.dumps(duplicate), None, "x = 9",
                             cell_id=None, expected_source="x = 1")
    assert not ambiguous.ok
    assert "matched 2 cells" in " ".join(ambiguous.diagnostics)

    missing = replace_cell(path, text, None, "z = 3",
                           cell_id=None, expected_source="not present")
    assert not missing.ok
    assert "matched 0 cells" in " ".join(missing.diagnostics)


def test_session_resolves_and_persists_notebook_cell_identity(tmp_path):
    notebook = {
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [
            {"id": "target-cell", "cell_type": "code", "metadata": {},
             "source": "print('same')", "execution_count": None, "outputs": []},
            {"id": "duplicate-cell", "cell_type": "code", "metadata": {},
             "source": "print('same')", "execution_count": None, "outputs": []},
        ],
    }
    path = tmp_path / "identity.ipynb"
    rendered = render_notebook(path, json.dumps(notebook), cell_id="target-cell")
    assert rendered.ok and len(rendered.data["cell_refs"]) == 1

    session = Session()
    session.path = tmp_path / "session.json"
    session.remember_notebook_cell("identity.ipynb", rendered.data["cell_refs"][0])
    ref, reason = session.resolve_notebook_cell("identity.ipynb", "print('same')")
    assert reason == ""
    assert ref["id"] == "target-cell"
    assert ref["index"] == 0

    session.save()
    restored = Session.load(session.path)
    ref, reason = restored.resolve_notebook_cell("identity.ipynb", "print('same')")
    assert reason == ""
    assert ref["id"] == "target-cell"

    # Two explicitly-read duplicate cells are ambiguous; never choose arbitrarily.
    second = render_notebook(path, json.dumps(notebook), cell_id="duplicate-cell")
    restored.remember_notebook_cell("identity.ipynb", second.data["cell_refs"][0])
    ref, reason = restored.resolve_notebook_cell("identity.ipynb", "print('same')")
    assert ref is None
    assert "multiple previously-read cells" in reason


def test_edit_notebook_cell_uses_opaque_receipt_not_rendered_source(tmp_path, monkeypatch):
    notebook_path = tmp_path / "Class 1.ipynb"
    notebook = {
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [
            {"id": "target", "cell_type": "code", "metadata": {},
             "source": ["value = 1"], "execution_count": None, "outputs": []},
            {"id": "duplicate", "cell_type": "code", "metadata": {},
             "source": ["value = 1"], "execution_count": None, "outputs": []},
        ],
    }
    notebook_path.write_text(json.dumps(notebook), encoding="utf-8")
    captured = {}
    ws = SimpleNamespace(
        sb=SimpleNamespace(path=tmp_path),
        con=SimpleNamespace(sensitive_excludes=()),
        index=SimpleNamespace(adapters=default_adapters()),
        try_edits=lambda edits, title: captured.update(edits=edits, title=title) or {},
    )
    session = Session()
    ctx = ToolContext(ws, None, None, perms=SimpleNamespace(mode="ask"), session=session)
    registry = default_registry()

    # Full reads produce an opaque token; the cell's rendered trailing newline
    # is presentation only and is never sent back as an expected-source string.
    read = registry.call("read_notebook", {
        "path": "Class 1.ipynb", "cell_id": "target"
    }, ctx)
    assert read.ok
    receipt_line = next(line for line in read.output.splitlines()
                        if line.startswith("CELL_READ_RECEIPT: "))
    receipt = receipt_line.split(": ", 1)[1]
    assert len(receipt) == 32
    assert "value = 1" in read.output

    # Equivalent nbformat source representation (list -> string) must not look
    # like a cell edit; hashing uses the logical concatenated source.
    equivalent = json.loads(notebook_path.read_text(encoding="utf-8"))
    equivalent["cells"][0]["source"] = "value = 1"
    notebook_path.write_text(json.dumps(equivalent), encoding="utf-8")

    monkeypatch.setattr(
        builtin_tools, "_edit_result",
        lambda result, title: ToolResult(True, f"captured {title}", mutated=True),
    )
    edited = registry.call("edit_notebook_cell", {
        "path": "Class 1.ipynb",
        "read_receipt": receipt,
        "source": "value = 2",
    }, ctx)
    assert edited.ok
    assert "cell_id='target'" in captured["title"]
    assert captured["edits"][0].replace_file is True
    assert session.notebook_refs == []


def test_notebook_receipt_rejects_real_source_change_and_is_consumed(tmp_path):
    notebook_path = tmp_path / "stale.ipynb"
    notebook = {
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [{"id": "target", "cell_type": "code", "metadata": {},
                   "source": "value = 1", "execution_count": None, "outputs": []}],
    }
    notebook_path.write_text(json.dumps(notebook), encoding="utf-8")
    ws = SimpleNamespace(
        sb=SimpleNamespace(path=tmp_path),
        con=SimpleNamespace(sensitive_excludes=()),
        index=SimpleNamespace(adapters=default_adapters()),
        try_edits=lambda edits, title: (_ for _ in ()).throw(AssertionError("stale edit must not reach workspace")),
    )
    session = Session()
    ctx = ToolContext(ws, None, None, perms=SimpleNamespace(mode="ask"), session=session)
    registry = default_registry()
    read = registry.call("read_notebook", {"path": "stale.ipynb", "cell_id": "target"}, ctx)
    receipt = next(line.split(": ", 1)[1] for line in read.output.splitlines()
                   if line.startswith("CELL_READ_RECEIPT: "))

    changed = json.loads(notebook_path.read_text(encoding="utf-8"))
    changed["cells"][0]["source"] = "value = 2"
    notebook_path.write_text(json.dumps(changed), encoding="utf-8")
    rejected = registry.call("edit_notebook_cell", {
        "path": "stale.ipynb", "read_receipt": receipt, "source": "value = 3",
    }, ctx)
    assert not rejected.ok
    assert "stale notebook cell" in rejected.output.lower()
    assert session.resolve_notebook_receipt("stale.ipynb", receipt)[0] is None

    replay = registry.call("edit_notebook_cell", {
        "path": "stale.ipynb", "read_receipt": receipt, "source": "value = 3",
    }, ctx)
    assert not replay.ok and "unknown, expired" in replay.output


def test_notebook_tools_force_structured_read_and_cell_edit(tmp_path):
    path = tmp_path / "Class 1.ipynb"
    path.write_text(json.dumps({
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [{"id": "cell-a", "cell_type": "code", "metadata": {},
                   "source": "print('hello')", "execution_count": None, "outputs": []}],
    }), encoding="utf-8")
    ws = SimpleNamespace(
        sb=SimpleNamespace(path=tmp_path),
        con=SimpleNamespace(sensitive_excludes=()),
        index=SimpleNamespace(adapters=default_adapters()),
    )
    session = Session()
    ctx = ToolContext(ws, None, None, perms=SimpleNamespace(mode="ask"), session=session)
    registry = default_registry()

    structured = registry.call("read_notebook", {"path": "Class 1.ipynb"}, ctx)
    assert structured.ok
    assert "========== CELL 0 BEGIN ==========" in structured.output
    assert "CELL_ID: cell-a" in structured.output
    assert "CELL_INDEX: 0" in structured.output
    assert 'CELL_SELECTOR_JSON: {"cell_id":"cell-a"}' in structured.output
    assert "print('hello')" in structured.output
    full_cell = registry.call("read_notebook", {"path": "Class 1.ipynb", "cell_id": "cell-a"}, ctx)
    assert full_cell.ok and "SOURCE_MODE: FULL" in full_cell.output
    assert "CELL_READ_RECEIPT: " in full_cell.output
    full_by_index = registry.call("read_notebook", {"path": "Class 1.ipynb", "cell_index": 0}, ctx)
    assert full_by_index.ok and "CELL_INDEX: 0" in full_by_index.output

    raw = registry.call("read_file", {"path": "Class 1.ipynb"}, ctx)
    assert not raw.ok and "read_notebook" in raw.output

    generic = registry.call("edit", {"edits": [{
        "file": "Class 1.ipynb", "search": "", "replace": "invalid raw notebook edit"
    }]}, ctx)
    assert not generic.ok and "edit_notebook_cell" in generic.output

    notebook_tool = registry.tools["edit_notebook_cell"]
    assert "read_receipt" in notebook_tool.json_schema()["required"]
    assert "expected_source" not in notebook_tool.params
    assert "cell_id" not in notebook_tool.params and "cell_index" not in notebook_tool.params



def test_notebook_code_edit_clears_stale_execution_state_and_preserves_metadata(tmp_path):
    notebook = {
        "nbformat": 4, "nbformat_minor": 5,
        "metadata": {"kernelspec": {"name": "python3"}, "custom": {"keep": True}},
        "cells": [{
            "id": "code-cell", "cell_type": "code",
            "metadata": {"tags": ["important"]},
            "execution_count": 7, "outputs": [
                {"output_type": "stream", "name": "stdout", "text": ["old result"]}
            ],
            "source": ["value = 1"],
        }],
    }
    path = tmp_path / "valid.ipynb"
    result = replace_cell(path, json.dumps(notebook), 0, "value = 2",
                          cell_id="code-cell", expected_source="value = 1")
    assert result.ok
    updated = json.loads(result.data)
    cell = updated["cells"][0]
    assert cell["source"] == ["value = 2"]   # list form kept (fixes.md 9.4)
    assert cell["execution_count"] is None
    assert cell["outputs"] == []
    assert cell["metadata"] == {"tags": ["important"]}
    assert updated["metadata"] == notebook["metadata"]
    assert parse_notebook(path, result.data).ok


def test_notebook_parser_rejects_invalid_structure_and_duplicate_cell_ids(tmp_path):
    valid = {
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [{
            "id": "same", "cell_type": "code", "metadata": {},
            "execution_count": None, "outputs": [], "source": "x = 1",
        }],
    }
    cases = []
    missing_outputs = json.loads(json.dumps(valid))
    del missing_outputs["cells"][0]["outputs"]
    cases.append((missing_outputs, "outputs must be an array"))
    bad_metadata = json.loads(json.dumps(valid))
    bad_metadata["cells"][0]["metadata"] = []
    cases.append((bad_metadata, "metadata must be an object"))
    duplicate_ids = json.loads(json.dumps(valid))
    duplicate_ids["cells"].append(dict(duplicate_ids["cells"][0]))
    cases.append((duplicate_ids, "duplicate cell id"))
    for document, expected in cases:
        result = parse_notebook(tmp_path / "invalid.ipynb", json.dumps(document))
        assert not result.ok
        assert expected in " ".join(result.diagnostics)

def test_jsx_diagnostics_use_jsx_aware_parser_instead_of_node_extension_check(tmp_path, monkeypatch):
    source = "const view = <section><h1>Hello</h1></section>;"
    observed = {}

    monkeypatch.setattr(
        "nsoh.adapters.polyglot.shutil.which",
        lambda name: "/usr/bin/node" if name == "node" else
        "/usr/bin/tsc" if name == "tsc" else None,
    )

    def fake_run(args, **kwargs):
        candidate = next(Path(arg) for arg in args if str(arg).endswith(".jsx"))
        declaration = next(Path(arg) for arg in args if str(arg).endswith(".d.ts"))
        observed["args"] = args
        observed["suffix"] = candidate.suffix
        observed["source"] = candidate.read_text(encoding="utf-8")
        observed["jsx_types"] = declaration.read_text(encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    result = JavaScriptAdapter().diagnostics(tmp_path / "component.jsx", source)

    assert result.ok
    assert observed["suffix"] == ".jsx"
    assert observed["source"] == source
    assert "--allowJs" in observed["args"]
    assert "--jsx" in observed["args"]
    assert observed["args"][observed["args"].index("--jsx") + 1] == "preserve"
    assert "declare namespace JSX" in observed["jsx_types"]
    assert "interface IntrinsicElements" in observed["jsx_types"]


def test_jsx_without_jsx_compiler_is_reported_as_not_run_not_a_syntax_error(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(
        "nsoh.adapters.polyglot.shutil.which",
        lambda name: "/usr/bin/node" if name == "node" else None,
    )
    monkeypatch.setattr(
        "nsoh.adapters.polyglot.subprocess.run",
        lambda *args, **kwargs: called.append(args),
    )

    result = JavaScriptAdapter().diagnostics(
        tmp_path / "component.jsx", "const view = <div />;"
    )

    assert not result.ok
    assert result.unsupported == ["diagnostics"]
    assert "NOT RUN" in result.output
    assert "does not parse JSX" in " ".join(result.diagnostics)
    assert called == []


def test_plain_js_in_jsx_file_uses_node_compatible_temporary_suffix(tmp_path, monkeypatch):
    observed = {}
    monkeypatch.setattr(
        "nsoh.adapters.polyglot.shutil.which",
        lambda name: "/usr/bin/node" if name == "node" else
        "/usr/bin/tsc" if name == "tsc" else None,
    )

    def fake_run(args, **kwargs):
        candidate = Path(args[-1])
        observed["args"] = args
        observed["suffix"] = candidate.suffix
        observed["source"] = candidate.read_text(encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    result = JavaScriptAdapter().diagnostics(tmp_path / "component.jsx", "const answer = 42;")

    assert result.ok
    assert observed["suffix"] == ".js"
    assert observed["args"][:2] == ["/usr/bin/node", "--check"]
    assert observed["source"] == "const answer = 42;"


def test_typescript_tsx_diagnostics_enable_jsx_and_supply_fallback_intrinsic_types(tmp_path, monkeypatch):
    observed = {}
    monkeypatch.setattr(
        "nsoh.adapters.polyglot.shutil.which",
        lambda name: "/usr/bin/tsc" if name == "tsc" else None,
    )

    def fake_run(args, **kwargs):
        tsx_file = next(Path(arg) for arg in args if str(arg).endswith(".tsx"))
        declaration = next(Path(arg) for arg in args if str(arg).endswith(".d.ts"))
        observed["args"] = args
        observed["source"] = tsx_file.read_text(encoding="utf-8")
        observed["jsx_types"] = declaration.read_text(encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    source = "export const View = () => <main>Hello</main>;"
    result = TypeScriptAdapter().diagnostics(tmp_path / "view.tsx", source)

    assert result.ok
    assert observed["source"] == source
    assert "--jsx" in observed["args"]
    assert observed["args"][observed["args"].index("--jsx") + 1] == "preserve"
    assert "declare namespace JSX" in observed["jsx_types"]
    assert "interface IntrinsicElements" in observed["jsx_types"]


def test_c_adapter_excludes_control_blocks_and_reports_complete_function_ranges(tmp_path):
    source = (
        "int helper(int x) {\n"
        "    return x + 1;\n"
        "}\n"
        "\n"
        "int main(void) {\n"
        "    if (helper(1) > 0) {\n"
        "        for (int i = 0; i < 1; ++i) {\n"
        "            while (i < 1) { helper(i); break; }\n"
        "        }\n"
        "    }\n"
        "    return 0;\n"
        "}\n"
    )
    result = CAdapter().parse(tmp_path / "main.c", source)

    assert result.ok
    assert [(symbol.name, symbol.kind, symbol.lineno, symbol.end_lineno)
            for symbol in result.symbols] == [
        ("helper", "function", 1, 3),
        ("main", "function", 5, 12),
    ]


def test_cpp_adapter_excludes_control_blocks_and_reports_method_range(tmp_path):
    source = (
        "class Engine {\n"
        "public:\n"
        "    int run() {\n"
        "        if (true) { return 1; }\n"
        "        return 0;\n"
        "    }\n"
        "};\n"
    )
    result = CppAdapter().parse(tmp_path / "engine.cpp", source)

    assert result.ok
    symbols = {(symbol.name, symbol.kind, symbol.lineno, symbol.end_lineno)
               for symbol in result.symbols}
    assert ("Engine", "class", 1, 1) in symbols
    assert ("run", "method", 3, 6) in symbols
    assert not any(symbol.name in {"if", "for", "while", "switch"}
                   for symbol in result.symbols)


def test_matlab_diagnostics_escape_apostrophes_in_candidate_path(tmp_path, monkeypatch):
    original = tmp_path / "Isaac's scripts" / "script.m"
    original.parent.mkdir()
    original.write_text("stale invalid source", encoding="utf-8")
    observed = {}

    monkeypatch.setattr(
        "nsoh.adapters.polyglot.shutil.which",
        lambda name: "/usr/bin/matlab" if name == "matlab" else None,
    )

    def fake_run(args, **kwargs):
        command = args[-1]
        observed["command"] = command
        assert "Isaac''s scripts" in command
        assert "source(" not in command
        literal = command.removeprefix("checkcode('").removesuffix("')")
        candidate = Path(literal.replace("''", "'"))
        observed["source"] = candidate.read_text(encoding="utf-8")
        observed["candidate"] = candidate
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    proposed = "function y = clean(x)\ny = x + 1;\nend"
    result = MatlabAdapter().diagnostics(original, proposed)

    assert result.ok
    assert observed["candidate"] != original
    assert observed["source"] == proposed

def test_matlab_execute_doubles_apostrophes_in_script_path(tmp_path, monkeypatch):
    script = tmp_path / "Isaac's scripts" / "run me.m"
    script.parent.mkdir()
    script.write_text("disp(1)", encoding="utf-8")
    observed = {}

    monkeypatch.setattr(
        "nsoh.adapters.polyglot.shutil.which",
        lambda name: "/usr/bin/matlab" if name == "matlab" else None,
    )

    def fake_run(args, **kwargs):
        observed["args"] = args
        observed["cwd"] = kwargs["cwd"]
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr("nsoh.adapters.polyglot.subprocess.run", fake_run)
    result = MatlabAdapter().execute(script, tmp_path, timeout=5)

    assert result.ok
    command = observed["args"][-1]
    assert "Isaac''s scripts" in command
    assert r"Isaac\'" not in command
    assert command.startswith("run('") and command.endswith("')")
    assert observed["cwd"] == str(tmp_path)



def test_notebook_builder_creates_valid_ids_metadata_and_clean_code_cells(tmp_path):
    built = build_notebook(tmp_path / "created.ipynb", [
        {"cell_type": "markdown", "source": "# Created notebook"},
        {"cell_type": "code", "source": "answer = 42", "metadata": {"tags": ["starter"]}},
        {"cell_type": "raw", "source": "raw payload"},
    ])
    assert built.ok, built.diagnostics
    document = json.loads(built.data)
    assert document["nbformat"] == 4 and document["nbformat_minor"] == 5
    assert document["metadata"]["kernelspec"]["name"] == "python3"
    assert document["metadata"]["language_info"]["name"] == "python"
    ids = [cell["id"] for cell in document["cells"]]
    assert len(ids) == len(set(ids)) == 3
    code = document["cells"][1]
    assert code["execution_count"] is None and code["outputs"] == []
    assert code["metadata"] == {"tags": ["starter"]}
    assert parse_notebook(tmp_path / "created.ipynb", built.data).ok


def test_notebook_builder_rejects_invalid_cell_specs_and_nonserializable_metadata(tmp_path):
    invalid_type = build_notebook(tmp_path / "bad.ipynb", [
        {"cell_type": "chart", "source": "not a notebook cell"}
    ])
    assert not invalid_type.ok and "cell_type" in " ".join(invalid_type.diagnostics)

    invalid_source = build_notebook(tmp_path / "bad.ipynb", [
        {"cell_type": "code", "source": 42}
    ])
    assert not invalid_source.ok and "source must be a string" in " ".join(invalid_source.diagnostics)

    invalid_metadata = build_notebook(tmp_path / "bad.ipynb", [
        {"cell_type": "markdown", "source": "hello", "metadata": {"bad": object()}}
    ])
    assert not invalid_metadata.ok and "serialize" in " ".join(invalid_metadata.diagnostics)


def test_notebook_cell_insertion_appends_or_inserts_without_losing_existing_state(tmp_path):
    original = {
        "nbformat": 4, "nbformat_minor": 5,
        "metadata": {"kernelspec": {"name": "python3"}, "custom": {"keep": True}},
        "cells": [
            {"id": "first", "cell_type": "markdown", "metadata": {"tags": ["intro"]},
             "source": "# Intro"},
            {"id": "second", "cell_type": "code", "metadata": {},
             "source": "old = True", "execution_count": 4, "outputs": []},
        ],
    }
    path = tmp_path / "insert.ipynb"
    inserted = insert_notebook_cell(path, json.dumps(original), "code", "new = 1", position=1)
    assert inserted.ok, inserted.diagnostics
    after_insert = json.loads(inserted.data)
    assert [cell.get("id") for cell in after_insert["cells"][:1]] == ["first"]
    assert after_insert["cells"][1]["source"] == "new = 1"
    assert after_insert["cells"][1]["execution_count"] is None
    assert after_insert["cells"][1]["outputs"] == []
    assert after_insert["cells"][2]["source"] == "old = True"
    assert after_insert["metadata"] == original["metadata"]

    appended = insert_notebook_cell(path, inserted.data, "markdown", "## End")
    assert appended.ok
    final = json.loads(appended.data)
    assert final["cells"][-1]["source"] == "## End"
    assert final["cells"][0]["metadata"] == {"tags": ["intro"]}

    bad_position = insert_notebook_cell(path, inserted.data, "raw", "x", position=99)
    assert not bad_position.ok and "position out of range" in " ".join(bad_position.diagnostics)


def test_notebook_creation_and_cell_insertion_use_workspace_verification(toy):
    cfg = HarnessConfig.load(toy)
    ws = Workspace(cfg, ScriptedLLM([]))
    try:
        ctx = ToolContext(ws, None, cfg, perms=Permissions(None, mode="auto"), session=Session())
        registry = default_registry()
        schema = registry.tools["create_notebook"].json_schema()["properties"]["cells"]
        assert schema["items"]["required"] == ["cell_type", "source"]
        invalid = registry.call("create_notebook", {
            "path": "notebooks/invalid.ipynb",
            "cells": [{"cell_type": "widget", "source": "not allowed"}],
        }, ctx)
        assert not invalid.ok and "cell_type" in invalid.output

        created = registry.call("create_notebook", {
            "path": "notebooks/demo.ipynb",
            "cells": [
                {"cell_type": "markdown", "source": "# Demo"},
                {"cell_type": "code", "source": "print('hello')"},
            ],
        }, ctx)
        assert created.ok, created.output
        assert created.mutated is True
        notebook_path = ws.sb.path / "notebooks" / "demo.ipynb"
        assert notebook_path.is_file()
        parsed = parse_notebook(notebook_path, notebook_path.read_text(encoding="utf-8"))
        assert parsed.ok and len(parsed.data["summary"]) == 2
        assert "VERIFIED" in created.output

        duplicate = registry.call("create_notebook", {"path": "notebooks/demo.ipynb"}, ctx)
        assert not duplicate.ok and "already exists" in duplicate.output

        added = registry.call("add_notebook_cell", {
            "path": "notebooks/demo.ipynb", "cell_type": "code",
            "source": "print('second')", "position": 1,
        }, ctx)
        assert added.ok, added.output
        final = json.loads(notebook_path.read_text(encoding="utf-8"))
        assert [cell["source"] for cell in final["cells"]] == [
            "# Demo", "print('second')", "print('hello')"
        ]
        assert final["cells"][1]["outputs"] == []
        assert ctx.session.notebook_refs == []
    finally:
        ws.close()


def test_python_eval_adopts_successful_file_changes_and_rolls_back_failed_execution(toy, monkeypatch):
    cfg = HarnessConfig.load(toy)
    ws = Workspace(cfg, ScriptedLLM([]))
    try:
        ctx = ToolContext(ws, None, cfg, perms=Permissions(None, mode="auto"))
        registry = default_registry()

        from nsoh.core.input_broker import InteractiveResult

        def successful_run(_code, cwd, **_kwargs):
            (Path(cwd) / "from_python.txt").write_text("created", encoding="utf-8")
            return InteractiveResult(0, "script finished")

        monkeypatch.setattr(builtin_tools, "run_interactive_python", successful_run, raising=False)
        created = registry.call("python_eval", {"code": "create file"}, ctx)
        assert created.ok and created.mutated is True
        assert (ws.sb.path / "from_python.txt").read_text(encoding="utf-8") == "created"
        assert any("from_python.txt" in item for item in created.output.splitlines())

        def failing_run(_code, cwd, **_kwargs):
            (Path(cwd) / "partial.txt").write_text("must roll back", encoding="utf-8")
            return InteractiveResult(1, "script failed")

        monkeypatch.setattr(builtin_tools, "run_interactive_python", failing_run, raising=False)
        failed = registry.call("python_eval", {"code": "write then fail"}, ctx)
        assert not failed.ok and failed.mutated is False
        assert not (ws.sb.path / "partial.txt").exists()
        assert "rolled back" in failed.output
    finally:
        ws.close()


def test_notebook_execution_supplies_input_values_to_temporary_copy(tmp_path, monkeypatch):
    import builtins
    notebook = tmp_path / "Class 1.ipynb"
    original = {
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [{
            "id": "interactive", "cell_type": "code", "metadata": {},
            "source": 'temp = int(input("what is the temp currently? "))',
            "execution_count": None, "outputs": [],
        }],
    }
    notebook.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(
        "nsoh.adapters.notebook.importlib.util.find_spec",
        lambda _name: object(),
    )
    observed = {}

    def fake_run_shell(command, cwd, timeout, env=None):
        copied = next(Path(cwd).glob(".nsoh-notebook-*-Class 1.ipynb"))   # hidden copy next to the notebook (9.1)
        prepared = json.loads(copied.read_text(encoding="utf-8"))
        observed["document"] = prepared
        bootstrap = prepared["cells"][0]["source"]
        original_input = builtins.input
        try:
            exec(bootstrap, {})
            observed["first"] = builtins.input("temperature? ")
            try:
                builtins.input("next? ")
            except RuntimeError as exc:
                observed["exhausted"] = str(exc)
            else:
                raise AssertionError("input() unexpectedly accepted a value after the supplied queue was empty")
        finally:
            builtins.input = original_input
        (copied.parent / "executed.ipynb").write_text(
            json.dumps(prepared), encoding="utf-8"
        )
        return SimpleNamespace(output="executed", rc=0, timed_out=False, secs=0.1)

    monkeypatch.setattr("nsoh.adapters.notebook.run_shell", fake_run_shell)
    result = execute_notebook(notebook, timeout=10, input_values=["303"])

    assert result.ok
    assert observed["first"] == "303"
    assert "NSOH_INPUT_REQUIRED" in observed["exhausted"]
    assert observed["document"]["cells"][1]["source"] == original["cells"][0]["source"]
    assert json.loads(notebook.read_text(encoding="utf-8")) == original


def test_notebook_execution_reports_missing_input_values_as_not_run(tmp_path, monkeypatch):
    notebook = tmp_path / "interactive.ipynb"
    notebook.write_text(json.dumps({
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [{
            "id": "input-cell", "cell_type": "code", "metadata": {},
            "source": 'name = input("Your name? ")',
            "execution_count": None, "outputs": [],
        }],
    }), encoding="utf-8")
    monkeypatch.setattr(
        "nsoh.adapters.notebook.importlib.util.find_spec",
        lambda _name: object(),
    )
    monkeypatch.setattr(
        "nsoh.adapters.notebook.run_shell",
        lambda *_args, **_kwargs: SimpleNamespace(
            output="Your name? RuntimeError: NSOH_INPUT_REQUIRED: provide one input_values entry",
            rc=1, timed_out=False, secs=0.1,
        ),
    )

    result = execute_notebook(notebook, timeout=10)

    assert not result.ok
    assert result.output.startswith("NOT RUN -")
    assert any("input_values" in item for item in result.diagnostics)


def test_execute_notebook_tool_forwards_input_values_and_exposes_schema(tmp_path, monkeypatch):
    notebook = tmp_path / "demo.ipynb"
    notebook.write_text("{}", encoding="utf-8")
    observed = {}

    def fake_execute(*args, **kwargs):
        observed["args"] = args
        observed["kwargs"] = kwargs
        return SimpleNamespace(ok=True, output="PASSED - notebook executed", diagnostics=[])

    monkeypatch.setattr("nsoh.adapters.notebook.execute_notebook", fake_execute)
    ctx = SimpleNamespace(
        ws=SimpleNamespace(sb=SimpleNamespace(path=tmp_path)),
        perms=SimpleNamespace(authorize=lambda *_args: (True, "approved")),
    )
    result = builtin_tools.execute_notebook_tool(
        {"path": "demo.ipynb", "input_values": ["303", "yes"]}, ctx
    )

    assert result.ok
    assert observed["kwargs"]["input_values"] == ["303", "yes"]
    schema = default_registry().tools["execute_notebook"].json_schema()["properties"]["input_values"]
    assert schema["type"] == "array"
    assert schema["items"]["type"] == "string"
