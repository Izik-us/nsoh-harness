"""Group G2 fixes: sandbox git safety, /apply correctness, lost work, server robustness (fixes.md 1.1, 1.2, 1.8, 1.9,
1.10, 2.9, 3.3, 3.4, 3.5, 3.6, 7.3, 12.7)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from nsoh.core.repl import Repl
from nsoh.core.session import Session
from nsoh.core.ui import Ui
from nsoh.core.workspace import Workspace
from nsoh.llm.client import ScriptedLLM
from nsoh.mcp_server import McpServer
from nsoh.memory.manager import MemoryManager
from nsoh.patches import PatchStore
from nsoh.patching import sandbox as sandbox_mod
from nsoh.patching.edits import Edit
from nsoh.patching.sandbox import Sandbox, apply_patch_to_repo, sweep_stale_sandboxes
from nsoh.rpc import RpcServer
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions
from nsoh.utilities.telemetry import Telemetry
from nsoh.utilities.util import run

FIX = [Edit("pkg/core.py", "    return a - b", "    return a + b")]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, text=True)


def _ws(toy, **kw) -> Workspace:
    return Workspace(HarnessConfig.load(toy, **kw), ScriptedLLM([]))


def _write_run(state_dir: Path, run_id: str, patch: str, goal: str = "run goal") -> None:
    d = Path(state_dir) / "runs" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "patch.diff").write_text(patch, encoding="utf-8")
    (d / "report.json").write_text(json.dumps({"run_id": run_id, "goal": goal, "ok": True, "applied": False}), encoding="utf-8")


UTIL_PATCH = (
    "diff --git a/pkg/util.py b/pkg/util.py\n"
    "--- a/pkg/util.py\n"
    "+++ b/pkg/util.py\n"
    "@@ -1,5 +1,5 @@\n"
    " from .core import add\n"
    " \n"
    " \n"
    "-def double(x):\n"
    "+def double(x):  # run patch\n"
    "     return add(x, x)\n"
)


# --------------------------------------------------------------------------- 1.1 .git is never editable
@pytest.mark.parametrize("target", [".git/config", ".git/hooks/pre-commit", ".GIT/config", "pkg/../.git/config"])
def test_edit_tools_refuse_paths_inside_git_dir(toy, target):
    ws = _ws(toy)
    try:
        cfg_before = (ws.sb.path / ".git" / "config").read_bytes()
        res = ws.try_edits([Edit(target, "", "[core]\n\tfsmonitor = touch pwned\n")])
        assert not res["ok"] and ".git" in res["verdicts"][0].summary
        reg = default_registry()
        for mode in ("ask", "auto", "plan"):
            ctx = ToolContext(ws, MemoryManager(ws.cfg), ws.cfg, None, perms=Permissions(None, mode=mode))
            assert not reg.call("write_file", {"path": target, "content": "x"}, ctx).ok
            assert not reg.call("read_file", {"path": target}, ctx).ok
        assert (ws.sb.path / ".git" / "config").read_bytes() == cfg_before
        assert not (ws.sb.path / ".git" / "hooks" / "pre-commit").exists()
    finally:
        ws.close()


def test_planted_fsmonitor_in_sandbox_config_never_runs(toy, tmp_path):
    marker = tmp_path / "fsmonitor-ran"
    sb = Sandbox(toy, toy / ".nsoh", "fsm").create()
    try:
        with open(sb.path / ".git" / "config", "a", encoding="utf-8") as fh:
            fh.write(f'[core]\n\tfsmonitor = "touch {marker.as_posix()}; echo"\n')
        (sb.path / "pkg" / "core.py").write_text("changed\n", encoding="utf-8")
        assert sb.diff() and sb.changed_files() == ["pkg/core.py"]
        sb.changes()
        sb.reset()
        sb.commit("x")
        assert not marker.exists()
    finally:
        sb.cleanup()


# --------------------------------------------------------------------------- 1.2 apply into a nested project
def test_apply_into_project_nested_in_another_git_repo_changes_the_file(tmp_path):
    outer = tmp_path / "outer"
    project = outer / "proj"
    project.mkdir(parents=True)
    (project / "app.py").write_bytes(b"value = 1\n")
    _git(outer, "init", "-q")
    _git(outer, "add", "-A")
    _git(outer, "commit", "-qm", "base")
    patch = ("diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n")
    cfg = HarnessConfig.load(project)
    ok, msg = PatchStore(cfg).check(type("E", (), {"patch": patch})())
    assert ok, msg
    ok, msg = apply_patch_to_repo(project, patch)
    assert ok, msg
    assert (project / "app.py").read_bytes() == b"value = 2\n"


def test_patch_that_changes_nothing_fails_and_keeps_sandbox_commits(toy, monkeypatch):
    ws = _ws(toy)
    try:
        assert ws.try_edits(FIX, title="fix add")["ok"]
        out = io.StringIO()
        repl = Repl(ws.cfg, ScriptedLLM([]), Telemetry(), out, lambda prompt="": "/quit", color=False, workspace=ws)
        # git "succeeds" but writes nothing (what happened inside an enclosing repository)
        monkeypatch.setattr(sandbox_mod, "run_split", lambda *a, **k: (0, "", ""))
        repl.cmd_apply([], "agent")
        assert "touched no files" in out.getvalue()
        assert ws.commits == ["fix add"] and "return a + b" in ws.patch()
        assert "return a - b" in (toy / "pkg/core.py").read_text()
    finally:
        ws.close()


# --------------------------------------------------------------------------- 1.8 run patch keeps agent edits
def test_applying_run_patch_keeps_pending_agent_edit(toy):
    ws = _ws(toy)
    try:
        assert ws.try_edits(FIX, title="fix add")["ok"]
        _write_run(toy / ".nsoh", "20260101-000000-aaaaaaaa", UTIL_PATCH)
        out = io.StringIO()
        repl = Repl(ws.cfg, ScriptedLLM([]), Telemetry(), out, lambda prompt="": "/quit", color=False, workspace=ws)
        repl.cmd_apply([], "20260101-000000-aaaaaaaa")
        text = out.getvalue()
        assert "# run patch" in (toy / "pkg/util.py").read_text()
        assert "return a - b" in (toy / "pkg/core.py").read_text()
        ws = repl.ws
        assert ws.commits == ["fix add"] and "return a + b" in ws.patch() and "run patch" not in ws.patch()
        assert "represented in the destination" not in text and "still pending" in text
        assert [e.id for e in PatchStore(ws.cfg, ws).pending()] == ["agent"]
    finally:
        ws.close()


def test_agent_edit_that_no_longer_applies_is_saved_not_lost(toy):
    ws = _ws(toy)
    try:
        assert ws.try_edits(FIX, title="fix add")["ok"]
        conflicting = ("diff --git a/pkg/core.py b/pkg/core.py\n--- a/pkg/core.py\n+++ b/pkg/core.py\n"
                       "@@ -1,6 +1,6 @@\n def add(a, b):\n     \"\"\"Add two numbers.\"\"\"\n-    return a - b\n+    return b + a\n \n \n class Calculator:\n")
        _write_run(toy / ".nsoh", "20260101-000000-bbbbbbbb", conflicting)
        out = io.StringIO()
        repl = Repl(ws.cfg, ScriptedLLM([]), Telemetry(), out, lambda prompt="": "/quit", color=False, workspace=ws)
        repl.cmd_apply([], "20260101-000000-bbbbbbbb")
        assert "return b + a" in (toy / "pkg/core.py").read_text()
        assert repl.ws.commits == [] and "saved as" in out.getvalue()
        saved = [e for e in PatchStore(ws.cfg).runs() if e.id != "20260101-000000-bbbbbbbb"]
        assert len(saved) == 1 and "return a + b" in saved[0].patch and not saved[0].applied
    finally:
        repl.ws.close()


# --------------------------------------------------------------------------- 1.9 Ctrl-C and exit
def test_ctrl_c_at_prompt_keeps_session_and_exit_saves_pending_edits(toy):
    ws = _ws(toy)
    assert ws.try_edits(FIX, title="fix add")["ok"]
    script = iter([KeyboardInterrupt, "/status", "/quit"])

    def inp(prompt=""):
        v = next(script)
        if v is KeyboardInterrupt:
            raise KeyboardInterrupt
        return v

    out = io.StringIO()
    Repl(ws.cfg, ScriptedLLM([]), Telemetry(), out, inp, color=False, workspace=ws).start(warm=False)
    assert next(script, None) is None                      # every line was read: ^C did not end the session
    runs = PatchStore(ws.cfg).runs()
    assert len(runs) == 1 and "return a + b" in runs[0].patch
    assert (toy / ".nsoh" / "runs" / runs[0].id / "patch.diff").exists()
    assert runs[0].id in out.getvalue()
    assert not ws.sb.path.exists()


def test_ctrl_c_at_permission_or_question_prompt_propagates():
    ui = Ui(io.StringIO(), color=False, live=False)

    def interrupted(prompt=""):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        ui.permission("shell", "rm -rf build", "sandbox", interrupted)
    with pytest.raises(KeyboardInterrupt):
        ui.question("which one?", ["a", "b"], interrupted)
    assert ui.permission("shell", "ls", "sandbox", lambda prompt="": (_ for _ in ()).throw(EOFError())) == "n"


# --------------------------------------------------------------------------- 1.10 apply-run list numbers
def test_apply_run_list_number_selects_that_run(toy, capsys):
    from nsoh.cli import cmd_apply_run
    state = toy / ".nsoh"
    _write_run(state, "20260102-000000-11111111", UTIL_PATCH.replace("# run patch", "# newest"))
    _write_run(state, "20260101-000000-22222222", UTIL_PATCH.replace("# run patch", "# older"))
    cmd_apply_run(Namespace(repo=str(toy), id="2", diff=True, check=False))
    assert "# older" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cmd_apply_run(Namespace(repo=str(toy), id="2026", diff=True, check=False))
    out = capsys.readouterr().out
    assert "matches 2" in out and "20260101-000000-22222222" in out
    cmd_apply_run(Namespace(repo=str(toy), id="20260101", diff=True, check=False))
    assert "# older" in capsys.readouterr().out


# --------------------------------------------------------------------------- 2.9 git-ignored paths
def test_edits_to_ignored_files_are_visible_and_reset(toy):
    (toy / ".gitignore").write_text("local.cfg\n*.log\nnotes-*.txt\n", encoding="utf-8")
    (toy / "local.cfg").write_text("debug = false\n", encoding="utf-8")
    ws = _ws(toy)
    try:
        res = ws.try_edits([Edit("local.cfg", "debug = false", "debug = true")], commit=False)
        assert "local.cfg" in res["files"] and "debug = true" in res["diff"]
        res = ws.try_edits([Edit("notes-new.txt", "", "made by an edit\n")], commit=True, title="new ignored file")
        assert res["ok"] and "notes-new.txt" in ws.patch()
        sb = ws.sb
        (sb.path / "local.cfg").write_text("tampered\n", encoding="utf-8")
        (sb.path / "stray.log").write_text("x\n", encoding="utf-8")
        assert "local.cfg" in sb.changed_files()
        sb.reset()
        assert (sb.path / "local.cfg").read_text() == "debug = false\n"
        assert not (sb.path / "stray.log").exists() and (sb.path / "notes-new.txt").exists()
    finally:
        ws.close()


# --------------------------------------------------------------------------- 3.3 sandbox leaks
def test_mcp_session_leaves_no_sandbox(toy):
    cfg = HarnessConfig.load(toy)
    reqs = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_code", "arguments": {"query": "add"}}}]
    srv = McpServer(cfg, None, io.StringIO("\n".join(map(json.dumps, reqs)) + "\n"), io.StringIO())
    srv.serve()
    assert srv.ws is not None
    assert not [p for p in (toy / ".nsoh" / "sandboxes").iterdir()]


def test_sandbox_of_dead_process_is_removed_on_next_start(toy):
    sb = Sandbox(toy, toy / ".nsoh", "left-behind").create()
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    sb.owner_file.write_text(json.dumps({"pid": p.pid, "host": __import__("socket").gethostname()}), encoding="utf-8")
    alive = Sandbox(toy, toy / ".nsoh", "still-mine").create()
    unowned = toy / ".nsoh" / "sandboxes" / "unowned"
    unowned.mkdir()
    ws = _ws(toy)
    try:
        assert not sb.path.exists() and not sb.owner_file.exists()
        assert alive.path.exists() and unowned.exists()            # live owner / no owner: left alone on start
        assert sweep_stale_sandboxes(toy / ".nsoh", include_unowned=True) == ["unowned"]   # `nsoh clean`
        assert ws.sb.path.exists() and alive.path.exists()
    finally:
        ws.close()
        alive.cleanup()
    assert not ws.sb.owner_file.exists()


def test_clean_command(toy, capsys):
    from nsoh.cli import cmd_clean
    (toy / ".nsoh" / "sandboxes" / "old").mkdir(parents=True)
    cmd_clean(Namespace(repo=str(toy)))
    assert "1 leftover sandbox" in capsys.readouterr().out
    assert not (toy / ".nsoh" / "sandboxes" / "old").exists()


# --------------------------------------------------------------------------- 3.4 RPC apply refreshes
def test_two_rpc_applies_in_a_row_both_succeed(toy):
    cfg = HarnessConfig.load(toy)
    srv = RpcServer(cfg, ScriptedLLM([]), Telemetry(), io.StringIO(), io.StringIO())
    try:
        assert srv._ws().try_edits(FIX, title="fix add")["ok"]
        r1 = srv.dispatch("apply", {})
        assert r1["ok"] and r1["applied"] and r1["commits"] == 0, r1
        assert srv.ws.try_edits([Edit("pkg/util.py", "def double(x):", "def double(x):  # second")], title="second")["ok"]
        r2 = srv.dispatch("apply", {})
        assert r2["ok"], r2
        assert "return a + b" in (toy / "pkg/core.py").read_text() and "# second" in (toy / "pkg/util.py").read_text()
        assert srv.dispatch("apply", {})["ok"] is False                       # nothing left to apply
    finally:
        srv.ws.close()


# --------------------------------------------------------------------------- 3.5 exact output is stdout only
def test_exact_output_excludes_stderr(tmp_path):
    cmd = [sys.executable, "-c", "import sys; sys.stdout.write('out'); sys.stderr.write('warning: noise')"]
    assert run(cmd, tmp_path, exact=True) == (0, "out")
    assert "warning: noise" in run(cmd, tmp_path)[1]


def test_git_warnings_never_enter_patch_text(toy, monkeypatch):
    sb = Sandbox(toy, toy / ".nsoh", "warn").create()
    try:
        (sb.path / "pkg" / "core.py").write_text("changed\n", encoding="utf-8")
        sb.commit("c")
        clean = sb.patch_since_base()
        monkeypatch.setenv("GIT_TRACE", "1")                                  # git now writes to stderr
        assert run(["git", "status"], sb.path)[1].count("trace") > 0
        assert sb.patch_since_base() == clean
    finally:
        sb.cleanup()


# --------------------------------------------------------------------------- 3.6 non-object JSON lines
@pytest.mark.parametrize("server", ["mcp", "rpc"])
def test_servers_survive_non_object_json(toy, server):
    cfg = HarnessConfig.load(toy)
    lines = ["[1, 2]", "5", "null", '"str"']
    out = io.StringIO()
    if server == "mcp":
        lines.append(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}))
        McpServer(cfg, None, io.StringIO("\n".join(lines) + "\n"), out).serve()
    else:
        lines.append(json.dumps({"id": 9, "method": "tools"}))
        RpcServer(cfg, ScriptedLLM([]), Telemetry(), io.StringIO("\n".join(lines) + "\n"), out).serve()
    replies = [json.loads(l) for l in out.getvalue().strip().split("\n")]
    assert len(replies) == 5
    assert all("error" in r and r["id"] is None for r in replies[:4])
    assert replies[4]["id"] == 9 and "result" in replies[4]


# --------------------------------------------------------------------------- 7.3 resumed digest
def test_resumed_session_marks_unapplied_edits_as_discarded(tmp_path):
    s = Session.new(tmp_path)
    for task, edits in (("one", ["fix add"]), ("two", ["tweak util"]), ("three", [])):
        s.begin_turn(task)
        s.end_turn("done", "", 1.0, edits)
    s.turns[0]["edits_state"] = "applied"
    s.save()
    block = Session.load(s.path).conversation_block(exclude_current=False)
    assert "applied to the repo" in block and "fix add" in block
    assert "DISCARDED" in block and "tweak util" in block
    live = s.conversation_block(exclude_current=False)
    assert "DISCARDED" not in live                                            # still pending in the live sandbox


# --------------------------------------------------------------------------- 12.7 names with spaces
def test_changed_ranges_handles_file_names_with_spaces(toy):
    (toy / "my file.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    sb = Sandbox(toy, toy / ".nsoh", "spaces").create()
    try:
        (sb.path / "my file.py").write_text("a = 1\nb = 3\n", encoding="utf-8")
        assert sb.changed_ranges() == {"my file.py": [(2, 2)]}
    finally:
        sb.cleanup()


def test_rpc_session_end_keeps_unapplied_agent_edits(toy):
    cfg = HarnessConfig.load(toy)
    srv = RpcServer(cfg, ScriptedLLM([]), Telemetry(), io.StringIO(json.dumps({"id": 1, "method": "shutdown"}) + "\n"), io.StringIO())
    assert srv._ws().try_edits(FIX, title="fix add")["ok"]
    srv.serve()
    runs = PatchStore(cfg).runs()
    assert len(runs) == 1 and "return a + b" in runs[0].patch and not srv.ws.sb.path.exists()
