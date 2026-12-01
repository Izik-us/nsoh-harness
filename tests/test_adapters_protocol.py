import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

from nsoh.index.store import Index
from nsoh.adapters.polyglot import CAdapter, CppAdapter, MatlabAdapter

from nsoh.adapters.notebook import execute_notebook, parse_notebook, replace_cell
from nsoh.adapters.registry import default_adapters, detect_adapter
from nsoh.reasoning.got import ThoughtGraph
from nsoh.tools.registry import ToolContext
from nsoh.tools.builtin import default_registry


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
    edited = replace_cell(notebook_path, text, 1, "x = 2")
    assert edited.ok
    adapter = detect_adapter(notebook_path)
    adapter_edit = adapter.edit(notebook_path, {"cell_index": 1, "source": "x = 3"})
    assert adapter_edit.ok
    assert json.loads(adapter_edit.data)["cells"][1]["source"] == "x = 3"
    saved = json.loads(edited.data)
    assert saved["metadata"]["kernelspec"]["name"] == "python3"
    assert saved["cells"][1]["metadata"]["tags"] == ["kept"]
    assert saved["cells"][1]["source"] == "x = 2"
    assert saved["cells"][1]["outputs"][0]["text"] == ["1"]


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
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    result = execute_notebook(notebook, timeout=10)
    assert not result.ok
    assert "NOT RUN" in result.output
    assert "Jupyter" in "\n".join(result.diagnostics)


def test_notebook_adapter_reports_kernel_capability():
    adapter = detect_adapter("demo.ipynb")
    assert adapter is not None
    assert adapter.language == "jupyter"
    assert adapter.capabilities()["notebook"]


def test_isolation_status_is_explicit(monkeypatch):
    from nsoh.isolation import capability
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
