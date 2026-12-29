"""Regression tests for fixes.md Part 8 (editing and encoding), Part 9 (notebooks), 10.5 step 3 and 12.21."""
import difflib
import json
import os
import stat
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from nsoh.adapters import notebook as nbmod
from nsoh.adapters.notebook import (
    _notebook_input_bootstrap,
    execute_notebook,
    insert_notebook_cell,
    render_notebook,
    replace_cell,
)
from nsoh.patching import edits as edits_mod
from nsoh.patching.edits import Edit, EditError, apply_edits
from nsoh.utilities import textio
from nsoh.utilities.textio import (
    TextFile,
    decode_bytes,
    read_file,
    write_file,
    write_text,
)


# ------------------------------------------------------------------------------------------------ 8.1
def test_crlf_edit_text_in_crlf_file_does_not_double_carriage_returns(tmp_path):
    p = tmp_path / "a.txt"
    p.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    apply_edits(tmp_path, [Edit("a.txt", "one\r\ntwo", "one\r\nTWO\r\nextra")])
    assert p.read_bytes() == b"one\r\nTWO\r\nextra\r\nthree\r\n"


def test_crlf_edit_text_in_lf_file_keeps_lf(tmp_path):
    p = tmp_path / "b.txt"
    p.write_bytes(b"one\ntwo\nthree\n")
    apply_edits(tmp_path, [Edit("b.txt", "two\r\n", "TWO\r\nmore\r\n")])
    assert p.read_bytes() == b"one\nTWO\nmore\nthree\n"


# ------------------------------------------------------------------------------------------------ 8.2
def test_one_character_edit_to_mixed_file_changes_only_that_character(tmp_path):
    p = tmp_path / "mixed.txt"
    original = b"alpha\r\nbeta\ngamma\rdelta\r\nepsilon\n"
    p.write_bytes(original)
    apply_edits(tmp_path, [Edit("mixed.txt", "gamma", "gamme")])
    assert p.read_bytes() == original.replace(b"gamma", b"gamme")


def test_new_lines_in_mixed_file_use_majority_style(tmp_path):
    p = tmp_path / "mixed.txt"
    p.write_bytes(b"a\r\nb\r\nc\nd\r\n")
    apply_edits(tmp_path, [Edit("mixed.txt", "b\nc", "b\nnew\nc")])
    assert p.read_bytes() == b"a\r\nb\r\nnew\r\nc\nd\r\n"


def test_textfile_write_back_of_mixed_file_is_byte_identical(tmp_path):
    p = tmp_path / "m.txt"
    data = b"x\ry\r\nz\nlast"
    p.write_bytes(data)
    tf = read_file(p)
    write_file(p, tf)
    assert p.read_bytes() == data


# ------------------------------------------------------------------------------------------------ 8.3
def test_rollback_restores_original_bytes_and_mode_after_failure_on_second_file(tmp_path, monkeypatch):
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first_bytes = b"caf\xe9\r\nline\nmore\r\x00tail"           # cp1252 text with mixed endings
    first.write_bytes(first_bytes)
    os.chmod(first, 0o640)
    original_mode = stat.S_IMODE(first.stat().st_mode)
    second.write_text("hello\n", encoding="utf-8")
    real = edits_mod.write_file
    calls = []

    def failing(path, tf, text=None):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(path, tf, text)

    monkeypatch.setattr(edits_mod, "write_file", failing)
    with pytest.raises(EditError, match="disk full"):
        apply_edits(tmp_path, [Edit("first.txt", "more", "MORE"), Edit("second.txt", "hello", "bye")])
    assert first.read_bytes() == first_bytes
    assert stat.S_IMODE(first.stat().st_mode) == original_mode


def test_keyboard_interrupt_during_write_rolls_back_and_propagates(tmp_path, monkeypatch):
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(b"a = 1\n")
    second.write_bytes(b"b = 2\n")
    real = edits_mod.write_file
    calls = []

    def interrupted(path, tf, text=None):
        calls.append(path)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(path, tf, text)

    monkeypatch.setattr(edits_mod, "write_file", interrupted)
    with pytest.raises(KeyboardInterrupt):
        apply_edits(tmp_path, [Edit("first.txt", "a = 1", "a = 9"), Edit("second.txt", "b = 2", "b = 9")])
    assert first.read_bytes() == b"a = 1\n"
    assert second.read_bytes() == b"b = 2\n"


# ------------------------------------------------------------------------------------------------ 8.4
def test_fuzzy_match_refuses_a_search_whose_block_shape_differs(tmp_path):
    p = tmp_path / "m.py"
    src = "def f(x):\n    if x:\n        y = 1\n    z = 2\n    return z\n"
    p.write_text(src)
    # The model's search puts `z = 2` inside the `if`; in the file it is outside. Applying it would move the line.
    with pytest.raises(EditError, match="not found"):
        apply_edits(tmp_path, [Edit("m.py", "if x:\n    y = 1\n    z = 2", "if x:\n    y = 1\n    z = 3")])
    assert p.read_text() == src


def test_fuzzy_match_reindents_with_tabs_in_a_tab_indented_file(tmp_path):
    p = tmp_path / "Makefile"
    p.write_text("all:\n\tcc -o app main.c\n\techo done\n")
    notes = []
    apply_edits(tmp_path, [Edit("Makefile", "all:\n    cc -o app main.c", "all:\n    cc -O2 -o app main.c")], notes)
    assert p.read_text() == "all:\n\tcc -O2 -o app main.c\n\techo done\n"
    assert any("indentation" in n for n in notes)


def test_fuzzy_deletion_removes_lines_without_leaving_a_blank_line(tmp_path):
    p = tmp_path / "d.py"
    p.write_text("def f():\n    a = 1\n    b = 2\n    return a\n")
    apply_edits(tmp_path, [Edit("d.py", "b = 2", "")])   # exact match: single occurrence substring
    p.write_text("def f():\n    a = 1\n    b = 2\n    c = 3\n    return a\n")
    apply_edits(tmp_path, [Edit("d.py", "  b = 2\n  c = 3", "")])   # needs the fuzzy path
    assert p.read_text() == "def f():\n    a = 1\n    return a\n"


# ------------------------------------------------------------------------------------------------ 8.5
def test_new_file_gets_umask_permissions(tmp_path):
    mask = os.umask(0o022)
    os.umask(mask)
    p = tmp_path / "new.txt"
    write_text(p, "x\n")
    assert stat.S_IMODE(p.stat().st_mode) == 0o666 & ~mask


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_write_through_symlink_keeps_the_link(tmp_path):
    target = tmp_path / "real.txt"
    target.write_text("old\n")
    link = tmp_path / "link.txt"
    link.symlink_to(target.name)
    write_text(link, "new\n", like=read_file(link))
    assert link.is_symlink()
    assert target.read_text() == "new\n"


# ------------------------------------------------------------------------------------------------ 8.6
def test_upgrade_to_utf8_rewrites_the_coding_declaration(tmp_path):
    p = tmp_path / "legacy.py"
    p.write_bytes(b"# -*- coding: latin-1 -*-\nNAME = 'caf\xe9'\n")
    notes = []
    apply_edits(tmp_path, [Edit("legacy.py", "NAME = 'café'", "NAME = 'café \u2248'")], notes)
    raw = p.read_bytes()
    assert raw.startswith(b"# -*- coding: utf-8 -*-\n")
    assert raw.decode("utf-8").endswith("NAME = 'café \u2248'\n")
    assert decode_bytes(raw, path_hint="legacy.py")[0].endswith("NAME = 'café \u2248'\n")
    compile(raw, "legacy.py", "exec")                       # Python reads it back correctly
    assert notes


@pytest.mark.parametrize("codec", [b"undefined", b"unicode_escape", b"rot13", b"no-such-codec"])
def test_unknown_or_non_text_declaration_is_ignored_and_never_raises(codec):
    data = b"# coding: " + codec + b"\nPATH = 'C:\\\\new\\\\table'\n"
    text, enc, _ = decode_bytes(data, path_hint="x.py")
    assert enc == "utf-8"
    assert "C:\\\\new\\\\table" in text
    assert TextFile(text, enc).encode()[0] == data


def test_trusted_prefix_matches_normalised_mac_codec_names():
    assert textio._norm("macintosh").startswith(textio._TRUSTED)
    assert textio._norm("mac_cyrillic").startswith(textio._TRUSTED)


# ------------------------------------------------------------------------------------------------ Part 9
def _nb(path, sources, kernel=None, minor=5):
    doc = {"nbformat": 4, "nbformat_minor": minor,
           "metadata": ({"kernelspec": kernel} if kernel else {}),
           "cells": [{"cell_type": "code", "id": f"c{i}", "metadata": {}, "execution_count": None,
                      "outputs": [], "source": s} for i, s in enumerate(sources)]}
    path.write_text(json.dumps(doc), encoding="utf-8")
    return doc


def _fake_nbconvert(monkeypatch, observed, outputs=None):
    monkeypatch.setattr(nbmod.importlib.util, "find_spec", lambda _name: object())

    def fake_run_shell(argv, cwd, timeout, env=None):
        source = Path(argv[-1])
        out_dir = Path(argv[argv.index("--output-dir") + 1])
        doc = json.loads(source.read_text(encoding="utf-8"))
        observed.update(source=source, out_dir=out_dir, cwd=Path(cwd), document=doc,
                        source_existed=source.exists(), config_dir_exists=Path(env["JUPYTER_CONFIG_DIR"]).is_dir())
        executed = json.loads(json.dumps(doc))
        for cell, outs in zip([c for c in executed["cells"]
                               if "nsoh-internal" not in c["metadata"].get("tags", [])], outputs or []):
            cell["outputs"] = outs
        (out_dir / "executed.ipynb").write_text(json.dumps(executed), encoding="utf-8")
        return SimpleNamespace(output="[NbConvertApp] Writing", rc=0, timed_out=False, secs=0.1)

    monkeypatch.setattr(nbmod, "run_shell", fake_run_shell)


def test_notebook_runs_from_its_own_directory_and_cleans_up(tmp_path, monkeypatch):
    sub = tmp_path / "analysis"
    sub.mkdir()
    nb = sub / "work.ipynb"
    _nb(nb, ["x = input('n? ')"])
    observed = {}
    _fake_nbconvert(monkeypatch, observed)
    result = execute_notebook(nb, tmp_path, 10, input_values=["4242"])
    assert result.ok, result
    assert observed["source"].parent == sub                      # nbconvert runs a notebook in its own directory
    assert observed["source"].name.startswith(".nsoh-notebook-")
    assert observed["config_dir_exists"]
    assert not observed["source"].exists()                       # hidden copy removed
    assert not observed["out_dir"].exists()                      # hidden output directory removed
    assert sorted(p.name for p in sub.iterdir()) == ["work.ipynb"]
    assert [p.name for p in tmp_path.iterdir()] == ["analysis"]


def test_notebook_without_input_values_runs_the_original_in_place(tmp_path, monkeypatch):
    nb = tmp_path / "plain.ipynb"
    _nb(nb, ["print(1)"])
    observed = {}
    _fake_nbconvert(monkeypatch, observed)
    assert execute_notebook(nb, tmp_path, 10).ok
    assert observed["source"] == nb.resolve()
    assert all("nsoh-internal" not in c["metadata"].get("tags", []) for c in observed["document"]["cells"])


def test_live_notebook_kernel_runs_in_the_notebook_directory(tmp_path, monkeypatch):
    sub = tmp_path / "nbdir"
    sub.mkdir()
    nb = sub / "live.ipynb"
    doc = _nb(nb, ["print('hi')"])
    seen = {}

    class FakeClient:
        def __init__(self, notebook, timeout, resources, allow_errors):
            seen["resources"] = resources
            self.nb = notebook

        def execute(self, cwd=None):
            seen["cwd"] = cwd
            self.nb["cells"][0]["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "hi\n"}]
            return self.nb

    fake_nbformat = types.ModuleType("nbformat")
    fake_nbformat.read = lambda p, as_version: json.loads(Path(p).read_text(encoding="utf-8"))
    fake_nbformat.writes = lambda d: json.dumps(d)
    nbclient = types.ModuleType("nbclient")
    client_mod = types.ModuleType("nbclient.client")
    client_mod.NotebookClient = FakeClient
    exc_mod = types.ModuleType("nbclient.exceptions")
    exc_mod.CellExecutionComplete = type("CellExecutionComplete", (Exception,), {})
    util_mod = types.ModuleType("nbclient.util")
    util_mod.ensure_async = lambda x: x
    for name, mod in {"nbformat": fake_nbformat, "nbclient": nbclient, "nbclient.client": client_mod,
                      "nbclient.exceptions": exc_mod, "nbclient.util": util_mod}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setattr(nbmod.importlib.util, "find_spec", lambda _name: object())
    result = execute_notebook(nb, tmp_path, 10, input_handler=lambda prompt, secret=False: "x")
    assert result.ok, result
    assert seen["cwd"] == str(sub.resolve())
    assert seen["resources"]["metadata"]["path"] == str(sub.resolve())
    assert "hi" in result.output
    assert doc  # original untouched


def test_execution_result_contains_cell_output_but_not_input_values_or_helper(tmp_path, monkeypatch):
    nb = tmp_path / "calc.ipynb"
    _nb(nb, ["t = int(input('temp? '))", "print('RESULT', t * 2)"])
    observed = {}
    outputs = [[{"output_type": "stream", "name": "stdout", "text": ["temp? "]}],
               [{"output_type": "stream", "name": "stdout", "text": ["RESULT 606606\n"]}]]
    _fake_nbconvert(monkeypatch, observed, outputs)
    result = execute_notebook(nb, tmp_path, 10, input_values=["303303"])
    assert result.ok
    assert "RESULT 606606" in result.output
    assert "303303" not in result.output
    assert "__nsoh" not in result.output and "__nsoh" not in result.data
    assert "303303" not in result.data
    data = json.loads(result.data)                               # valid JSON, helper cell removed
    assert len(data["cells"]) == 2


def test_execute_notebook_tool_returns_cell_outputs(tmp_path, monkeypatch):
    from nsoh.tools import builtin as builtin_tools
    nb = tmp_path / "show.ipynb"
    _nb(nb, ["print('VISIBLE-42')"])
    observed = {}
    _fake_nbconvert(monkeypatch, observed, [[{"output_type": "stream", "name": "stdout", "text": "VISIBLE-42\n"}]])
    ctx = SimpleNamespace(ws=SimpleNamespace(sb=SimpleNamespace(path=tmp_path)),
                          perms=SimpleNamespace(authorize=lambda *_a: (True, "ok")))
    result = builtin_tools.execute_notebook_tool({"path": "show.ipynb", "input_values": []}, ctx)
    assert result.ok
    assert "VISIBLE-42" in result.output


def test_r_kernel_notebook_gets_no_python_helper(tmp_path, monkeypatch):
    nb = tmp_path / "r.ipynb"
    _nb(nb, ["print('hi')"], kernel={"name": "ir", "language": "R", "display_name": "R"})
    observed = {}
    _fake_nbconvert(monkeypatch, observed)
    assert execute_notebook(nb, tmp_path, 10).ok
    assert len(observed["document"]["cells"]) == 1
    refused = execute_notebook(nb, tmp_path, 10, input_values=["a"])
    assert not refused.ok and refused.output.startswith("NOT RUN") and "Python" in refused.output


def test_bootstrap_values_survive_characters_outside_the_basic_plane():
    import builtins
    original = builtins.input
    try:
        exec(_notebook_input_bootstrap(["\U0001f600 smile", "plain"]), {})
        assert builtins.input() == "\U0001f600 smile"
        assert builtins.input() == "plain"
    finally:
        builtins.input = original


NB_STYLES = {
    "nbformat": lambda d: json.dumps(d, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
    "indent2-escaped-no-newline": lambda d: json.dumps(d, indent=2, ensure_ascii=True),
    "compact": lambda d: json.dumps(d, separators=(",", ":"), ensure_ascii=False),
}


def _styled_doc():
    return {"nbformat": 4, "nbformat_minor": 4,
            "metadata": {"kernelspec": {"name": "python3", "language": "python", "display_name": "Py"}},
            "cells": [{"cell_type": "markdown", "metadata": {}, "source": ["# Título\n", "intro"]},
                      {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                       "source": ["x = 1\n", "y = 2"]},
                      {"cell_type": "markdown", "metadata": {}, "source": ["the end"]}]}


@pytest.mark.parametrize("style", sorted(NB_STYLES))
def test_one_character_cell_edit_keeps_notebook_formatting(tmp_path, style):
    text = NB_STYLES[style](_styled_doc())
    path = tmp_path / "s.ipynb"
    result = replace_cell(path, text, 1, "x = 1\ny = 3", expected_source="x = 1\ny = 2")
    assert result.ok, result.diagnostics
    assert result.data == text.replace("y = 2", "y = 3")
    diff = [l for l in difflib.unified_diff(text.splitlines(), result.data.splitlines(), lineterm="", n=0)
            if l[:1] in "+-" and not l.startswith(("+++", "---"))]
    assert len(diff) <= 2


def test_insert_into_older_format_notebook_adds_no_cell_id_and_keeps_style(tmp_path):
    text = NB_STYLES["nbformat"](_styled_doc())
    path = tmp_path / "old.ipynb"
    inserted = insert_notebook_cell(path, text, "code", "z = 3\nw = 4", position=3)
    assert inserted.ok, inserted.diagnostics
    doc = json.loads(inserted.data)
    assert all("id" not in c for c in doc["cells"])
    assert doc["cells"][3]["source"] == ["z = 3\n", "w = 4"]
    assert inserted.data.endswith("\n")
    removed = [l for l in difflib.unified_diff(text.splitlines(), inserted.data.splitlines(), lineterm="", n=0)
               if l.startswith("-") and not l.startswith("---")]
    assert len(removed) <= 1                                     # only the previous last cell's closing brace
    replaced = replace_cell(path, NB_STYLES["compact"](_styled_doc()), 1, "q", expected_source="x = 1\ny = 2")
    inserted2 = insert_notebook_cell(path, NB_STYLES["compact"](_styled_doc()), "raw", "r")
    assert replaced.data.endswith("}") and inserted2.data.endswith("}")   # same trailing-newline policy


def test_lone_surrogates_in_cells_do_not_raise_and_survive(tmp_path):
    text = ('{"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": ['
            '{"cell_type": "code", "id": "a", "metadata": {}, "execution_count": null, "outputs": [],'
            ' "source": "s = \'\\ud800\'"},'
            '{"cell_type": "code", "id": "b", "metadata": {}, "execution_count": null, "outputs": [],'
            ' "source": "t = 1"}]}')
    path = tmp_path / "sur.ipynb"
    rendered = render_notebook(path, text, cell_index=0)
    assert rendered.ok
    assert replace_cell(path, text, 0, "s = 1", expected_source_sha256=rendered.data["cell_refs"][0]["source_sha256"]).ok
    digest = render_notebook(path, text, cell_index=1).data["cell_refs"][0]["source_sha256"]
    edited = replace_cell(path, text, 1, "t = 2", cell_id="b", expected_source_sha256=digest)
    assert edited.ok, edited.diagnostics
    assert "\\ud800" in edited.data
    edited.data.encode("utf-8")                                  # writable as UTF-8
    assert json.loads(edited.data)["cells"][0]["source"] == "s = '\ud800'"


# ------------------------------------------------------------------------------------------------ 10.5 step 3
def test_closest_match_hint_is_fast_on_a_large_file(tmp_path):
    lines = [f"value_{i} = compute({i}, {i * 7})" for i in range(200_000)]
    (tmp_path / "big.py").write_text("\n".join(lines) + "\n")
    search = "\n".join(f"value_{i} = compute({i}, {i * 7 + 1})" for i in range(100_000, 100_040))
    t0 = time.time()
    with pytest.raises(EditError, match="closest|no similar"):
        apply_edits(tmp_path, [Edit("big.py", search, "x = 1")])
    assert time.time() - t0 < 5


def test_closest_match_hint_still_points_at_the_near_miss():
    lines = ["a = 1", "def f():", "    return 41", "b = 2"]
    hint = edits_mod._closest(lines, ["def f():", "    return 42"])
    assert "lines 2-3" in hint


# ------------------------------------------------------------------------------------------------ 12.21
@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_list_dir_works_when_the_sandbox_path_contains_a_symlink(tmp_path):
    from nsoh.tools import builtin as builtin_tools
    real = tmp_path / "real"
    (real / "pkg").mkdir(parents=True)
    (real / "pkg" / "mod.py").write_text("x = 1\n")
    link = tmp_path / "link"
    link.symlink_to(real)
    ctx = SimpleNamespace(ws=SimpleNamespace(sb=SimpleNamespace(path=link),
                                             con=SimpleNamespace(sensitive_excludes=[])))
    result = builtin_tools.list_dir({"path": "pkg"}, ctx)
    assert result.ok, result.output
    assert "mod.py" in result.output


# --------------------------------------------------------------------------- 8.4 step 4: fuzzy match is reported
def test_fuzzy_match_is_reported_in_the_edit_tool_result(toy):
    from nsoh.core.workspace import Workspace
    from nsoh.llm.client import ScriptedLLM
    from nsoh.memory.manager import MemoryManager
    from nsoh.tools.builtin import edit
    from nsoh.tools.registry import ToolContext
    from nsoh.utilities.config import HarnessConfig
    from nsoh.utilities.permissions import Permissions

    ws = Workspace(HarnessConfig.load(toy), ScriptedLLM([]))
    try:
        ctx = ToolContext(ws, MemoryManager(ws.cfg), ws.cfg, None, perms=Permissions(None, mode="auto"))
        # search text with the indentation dropped: only matches through the whitespace-tolerant path
        search = '  def add(a, b):\n      """Add two numbers."""\n      return a - b'      # shifted by two spaces
        replace = 'def add(a, b):\n    """Add two numbers."""\n    return a + b'
        res = edit({"edits": [{"file": "pkg/core.py", "search": search, "replace": replace}]}, ctx)
        assert res.ok, res.output
        assert "only after ignoring indentation" in res.output
    finally:
        ws.close()
