import io
import json
import os
import sys
import types

import pytest
from conftest import GOOD_EDIT

from nsoh.core.agent import AgentLoop
from nsoh.core.repl import Repl
from nsoh.core.session import Session
from nsoh.core.ui import ThoughtStreamer, Ui
from nsoh.core.workspace import Workspace
from nsoh.index.store import Index
from nsoh.llm.client import ScriptedLLM
from nsoh.memory.manager import MemoryManager
from nsoh.orchestrator.machine import Orchestrator
from nsoh.orchestrator.state import Subtask
from nsoh.patches import PatchStore
from nsoh.patching.edits import Edit
from nsoh.tools import builtin
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions, is_readonly
from nsoh.utilities.shell import run_shell
from nsoh.utilities.telemetry import CallStats, Telemetry

FIX = {"edits": [{"file": "pkg/core.py", "search": "    return a - b", "replace": "    return a + b"}], "title": "fix add"}


def act(tool, args=None, thought="t", graph=None, also=None):
    d = {"thought": thought, "graph": graph or [], "action": {"tool": tool, "args": args or {}}}
    if also:
        d["also"] = also
    return d


def make(toy, script, **kw):
    cfg = HarnessConfig.load(toy, **{"require_read_before_edit": False, **kw.pop("cfg", {})})
    llm = ScriptedLLM(script)
    ws = Workspace(cfg, llm)
    mem = MemoryManager(cfg)
    events = []
    kw.setdefault("perms", Permissions(None, mode="auto"))
    ag = AgentLoop(ws, llm, default_registry(), mem, cfg, on_event=lambda k, d: events.append((k, d)), use_rag=False, **kw)
    return ag, ws, mem, llm, events


# ------------------------------------------------------------------ continuity across messages
def test_ui_renders_harness_owned_execution_plan_and_progress():
    out = io.StringIO()
    ui = Ui(out=out, color=False, live=False)
    items = [
        {"id": "read", "description": "Read target source", "status": "completed", "required": True},
        {"id": "change", "description": "Commit requested edit", "status": "pending", "required": True},
        {"id": "callers", "description": "Check callers", "status": "pending", "required": False},
    ]
    ui.on_event("task_plan", {"task": "edit the notebook cell", "items": items})
    ui.on_event("task_progress", {"items": items})
    rendered = out.getvalue()
    assert "EXECUTION PLAN / TODO" in rendered
    assert "Read target source" in rendered and "Commit requested edit" in rendered
    assert "TODO progress 1/2" in rendered and "pending: change" in rendered


def test_session_carries_conversation_graph_and_facts_across_messages(toy):
    sess = Session.new(HarnessConfig.load(toy).state_dir)
    ag, ws, mem, llm, ev = make(toy, [
        act("find_callers", {"symbol": "add"}, graph=[{"op": "add", "kind": "hypothesis", "text": "add is the root cause", "parent": "g1"}]),
        act("final", {"answer": "add has callers total and double"}),
        act("final", {"answer": "second answer"})], session=sess)
    ag.run("who calls add?")
    ag.run("and what did we learn?")
    prompt2 = llm.calls[2]["messages"][1]["content"]
    assert "CONVERSATION SO FAR" in prompt2 and "who calls add?" in prompt2 and "add has callers total and double" in prompt2
    assert "LEARNED RELATIONSHIPS" in prompt2 and "double uses add" in prompt2
    assert "add is the root cause" in prompt2                     # the reasoning graph survived the new message
    # restart: a brand-new process resumes the same memory from disk
    s2 = Session.load(sess.path)
    mem2 = MemoryManager(HarnessConfig.load(toy))
    assert len(s2.turns) == 2 and s2.got.nodes["h1"].text == "add is the root cause" and any(f.kind == "relation" for f in mem2.ledger.facts)
    ws.close()


def test_relationships_survive_an_edit_but_stale_facts_do_not(toy):
    ag, ws, mem, llm, ev = make(toy, [
        act("read_symbol", {"symbol": "pkg/core.py::add"}), act("find_callers", {"symbol": "add"}),
        act("edit", FIX), act("final", {"answer": "done"})])
    ag.run("fix add")
    rel = [f for f in mem.ledger.facts if f.kind == "relation"]
    assert rel and all(not f.stale for f in rel)                  # re-verified against the call graph after pkg/core.py changed
    assert any(f.stale and "def add" in f.text for f in mem.ledger.facts)   # the signature fact was invalidated
    ws.close()


# ------------------------------------------------------------------ loop logic
def test_identical_call_is_allowed_again_after_the_state_changes(toy):
    ag, ws, mem, llm, ev = make(toy, [act("run_tests", {"paths": ["tests"]}), act("edit", FIX), act("run_tests", {"paths": ["tests"]}), act("final", {"answer": "ok"})])
    res = ag.run("fix and re-run")
    runs = [s for s in res.steps if s.tool == "run_tests"]
    assert len(runs) == 2 and not any(s.cached for s in runs) and "PASSED" in runs[1].obs
    ws.close()


def test_repeat_is_answered_from_cache_then_stops_after_loop_limit(toy):
    ag, ws, mem, llm, ev = make(toy, [act("search_code", {"query": "add"})], cfg={"loop_limit": 3})
    res = ag.run("x", max_steps=20)
    assert res.stopped == "loop" and res.steps[1].cached == 1 and "nothing has changed" in res.steps[1].obs
    assert [k for k, _ in ev].count("nudge") == 2
    ws.close()


def test_also_batches_readonly_calls_and_skips_writers(toy):
    ag, ws, mem, llm, ev = make(toy, [act("search_code", {"query": "mean"}, also=[{"tool": "find_callers", "args": {"symbol": "add"}}, {"tool": "edit", "args": FIX}]),
                                      act("final", {"answer": "ok"})], cfg={"strict_schema": False})   # strict decoding forbids writers in `also` already
    res = ag.run("look around")
    assert [s.tool for s in res.steps] == ["search_code", "find_callers"] and res.steps[1].batch and not ws.commits
    assert "skipped ['edit']" in res.steps[-1].obs
    ws.close()


def test_step_limit_asks_before_stopping(toy):
    asked = []
    ag, ws, *_ = make(toy, [act("search_code", {"query": "a"}), act("search_code", {"query": "b"}), act("search_code", {"query": "c"}), act("final", {"answer": "done"})],
                      confirm_continue=lambda n: asked.append(n) or 5)
    res = ag.run("x", max_steps=2)
    assert asked == [2] and res.ok and res.final == "done"
    ag2, ws2, *_ = make(toy, [act("search_code", {"query": "a"}), act("search_code", {"query": "b"}), act("search_code", {"query": "c"})], confirm_continue=lambda n: 0)
    assert ag2.run("x", max_steps=2).stopped == "max-steps"
    ws.close(), ws2.close()


def test_graph_evidence_may_only_cite_executed_steps(toy):
    ag, ws, mem, llm, ev = make(toy, [act("search_code", {"query": "add"}, graph=[{"op": "add", "kind": "hypothesis", "text": "h", "parent": "g1"},
                                                                                    {"op": "evidence", "id": "h1", "stance": "supports", "text": "x", "source": 1}]),
                                      act("final", {"answer": "ok"})])
    ag.run("x")
    g = [d for k, d in ev if k == "graph"][0]
    assert g["errors"]                                            # step 1 had not executed yet when the reply arrived
    ws.close()


def test_agent_prompt_carries_constitution_and_is_cache_friendly(toy):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([act("final", {"answer": "ok"})])
    ws = Workspace(cfg, llm)
    ws.con.invariants.append("never touch pkg/old.py")
    ag = AgentLoop(ws, llm, default_registry(), MemoryManager(cfg), cfg, use_rag=False)
    ag.run("anything")
    msgs = llm.calls[0]["messages"]
    assert "never touch pkg/old.py" in msgs[0]["content"] and "AVAILABLE TOOLS" in msgs[0]["content"]
    u = msgs[1]["content"]
    assert u.index("# TASK") < u.index("# REASONING GRAPH")      # stable first, volatile graph last
    ws.close()


# ------------------------------------------------------------------ shell + permissions
@pytest.mark.parametrize("cmd,ro", [("ls -la", True), ("dir pkg", True), ("git status && git diff", True), ("cat a | grep x", True), ("git push origin x", False),
                                    ("echo hi > f", False), ("find . -delete", False), ("sed -i s/a/b/ f", False), ("git branch -D x", False), ("pytest -x", True)])
def test_readonly_classifier(cmd, ro):
    assert is_readonly(cmd, "sandbox") is ro



@pytest.mark.parametrize("command", ["env python -c 'print(1)'", "sort -o output.txt input.txt"])
def test_mutating_env_and_sort_commands_are_not_readonly(command):
    assert not is_readonly(command, "sandbox")


def test_windows_heredoc_is_dispatched_to_bash_not_cmd(tmp_path, monkeypatch):
    import nsoh.utilities.shell as shell_module

    calls = []

    class Stream:
        def __init__(self):
            self.lines = iter([b"created\\n", b""])

        def readline(self, size=-1):
            return next(self.lines)

    class Process:
        pid = 1
        returncode = 0

        def __init__(self):
            self.stdout = Stream()

        def wait(self):
            return 0

    monkeypatch.setattr(shell_module, "os", types.SimpleNamespace(name="nt", path=os.path))
    monkeypatch.setattr(shell_module, "wrap_command", lambda cmd, cwd: (cmd, False))
    monkeypatch.setattr(shell_module.shutil, "which", lambda name: r"C:\\Program Files\\Git\\bin\\bash.exe" if name == "bash" else None)
    monkeypatch.setattr(
        shell_module.subprocess, "run",
        lambda *args, **kwargs: types.SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        shell_module.subprocess, "Popen",
        lambda *args, **kwargs: (calls.append((args, kwargs)) or Process()),
    )
    command = "cat <<'EOF' > notebook.ipynb\n{}\nEOF"
    result = run_shell(command, tmp_path)
    assert result.rc == 0 and "created" in result.output
    assert calls[0][0][0][0].endswith("bash.exe")
    assert calls[0][0][0][1:4] == ["--noprofile", "--norc", "-c"]
    assert calls[0][0][0][4] == command
    assert calls[0][1]["shell"] is False


def test_windows_heredoc_fails_clearly_when_bash_is_unavailable(tmp_path, monkeypatch):
    import nsoh.utilities.shell as shell_module

    calls = []
    monkeypatch.setattr(shell_module, "os", types.SimpleNamespace(name="nt", path=os.path))
    monkeypatch.setattr(shell_module, "wrap_command", lambda cmd, cwd: (cmd, False))
    monkeypatch.setattr(shell_module.shutil, "which", lambda name: None)
    monkeypatch.setattr(shell_module.subprocess, "Popen", lambda *args, **kwargs: calls.append(args))
    result = run_shell("cat <<EOF\ncontent\nEOF", tmp_path)
    assert result.rc == 127
    assert "Windows PowerShell was not found" in result.output
    assert calls == []


def test_heredoc_detection_ignores_quoted_text():
    from nsoh.utilities.shell import _requires_bash_heredoc

    assert _requires_bash_heredoc("cat <<EOF\ntext\nEOF")
    assert not _requires_bash_heredoc("echo 'literal << token'")
    assert not _requires_bash_heredoc('echo "literal << token"')


@pytest.mark.parametrize(
    "command,expected",
    [
        ("cat <<EOF\ntext\nEOF", "bash"),
        ("Get-ChildItem -Recurse", "powershell"),
        ("dir /b", "cmd"),
        ("git status", None),
    ],
)
def test_windows_shell_detection(command, expected):
    from nsoh.utilities.shell import _detect_windows_shell

    assert _detect_windows_shell(command) == expected


def test_system_prompt_identifies_runtime_shell_environment(monkeypatch):
    from nsoh.core import prompting
    from nsoh.tools.builtin import default_registry

    monkeypatch.setattr(prompting, "os", types.SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setattr(prompting.platform, "system", lambda: "Windows")
    monkeypatch.setattr(prompting.shutil, "which", lambda name: {
        "pwsh": r"C:\\PowerShell\\pwsh.exe",
        "powershell": None,
        "bash": r"C:\\Git\\bin\\bash.exe",
    }.get(name))
    prompt = prompting.build_system(default_registry(), mode="ask")
    assert "OS=Windows" in prompt
    assert "shell=auto-detect" in prompt
    assert "PowerShell=yes" in prompt and "Bash=yes" in prompt
    assert "fallback=Windows-PowerShell" in prompt and "typed-tools-first" in prompt


def test_shell_uses_shell_for_globs_and_environment_variables(tmp_path, monkeypatch):
    import nsoh.utilities.shell as shell_module

    calls = []

    class Stream:
        def __init__(self):
            self.lines = iter([b"expanded\\n", b""])

        def readline(self, size=-1):
            return next(self.lines)

    class Process:
        pid = 1
        returncode = 0

        def __init__(self):
            self.stdout = Stream()

        def wait(self):
            return 0

    monkeypatch.setattr(shell_module, "wrap_command", lambda cmd, cwd: (cmd, False))
    monkeypatch.setattr(
        shell_module.subprocess, "Popen",
        lambda *args, **kwargs: (calls.append((args, kwargs)) or Process()),
    )
    monkeypatch.setattr(
        shell_module.shutil, "which",
        lambda name: r"C:\PowerShell\pwsh.exe" if name == "pwsh" else None,
    )
    monkeypatch.setattr(
        shell_module.subprocess, "run",
        lambda *args, **kwargs: types.SimpleNamespace(returncode=0),
    )
    result = run_shell(
        "printf '%s\\n' $NSOH_TEST_GLOB *.py",
        tmp_path,
        env={"NSOH_TEST_GLOB": "value"},
    )
    assert result.rc == 0
    assert calls
    if os.name == "nt":
        assert calls[0][1]["shell"] is False
        assert "-Command" in calls[0][0][0]
        assert "$NSOH_TEST_GLOB = $env:NSOH_TEST_GLOB" in calls[0][0][0][-1]
    else:
        assert calls[0][1]["shell"] is True


def test_shell_output_limit_applies_to_live_streaming(tmp_path):
    streamed = []
    result = run_shell(f"\"{sys.executable}\" -c \"print('x' * 30)\"", tmp_path, max_bytes=8, on_line=streamed.append)
    assert result.rc == 0 and "output exceeded 8 bytes" in result.output
    assert streamed == ["…[live output exceeded 8 bytes; further lines suppressed]"]


def test_windows_shell_detection_falls_back_to_powershell(tmp_path, monkeypatch):
    import nsoh.utilities.shell as shell_module

    calls = []

    class Process:
        pid = 1
        returncode = 0

        def __init__(self):
            self.stdout = Stream()

        def wait(self):
            return 0

    class Stream:
        def __init__(self):
            self.lines = iter([b"ok\n", b""])

        def readline(self, size=-1):
            return next(self.lines)

    monkeypatch.setattr(shell_module, "os", types.SimpleNamespace(name="nt", path=os.path))
    monkeypatch.setattr(shell_module, "wrap_command", lambda cmd, cwd: (cmd, False))
    monkeypatch.setattr(
        shell_module.shutil, "which",
        lambda name: {
            "bash": r"C:\Windows\System32\bash.exe",
            "pwsh": r"C:\PowerShell\pwsh.exe",
        }.get(name),
    )
    monkeypatch.setattr(
        shell_module.subprocess, "run",
        lambda args, **kwargs: types.SimpleNamespace(returncode=0 if args[0].endswith("pwsh.exe") else 1),
    )
    monkeypatch.setattr(
        shell_module.subprocess, "Popen",
        lambda *args, **kwargs: (calls.append((args, kwargs)) or Process()),
    )
    result = run_shell("cat <<EOF\ncontent\nEOF", tmp_path)
    assert result.rc == 0
    argv = calls[0][0][0]
    assert argv[:3] == [r"C:\PowerShell\pwsh.exe", "-NoProfile", "-Command"]
    assert argv[3].startswith("cat <<EOF\ncontent\nEOF")
    assert "$LASTEXITCODE" in argv[3]


def test_permission_decisions():
    p = Permissions(None)
    assert p.decide("shell", "rm -rf /")[0] == "deny" and p.decide("shell", "sudo ls")[0] == "deny"
    assert p.decide("shell", "ls")[0] == "allow" and p.decide("shell", "touch x")[0] == "ask"
    p.add("shell(touch)", persist=False)
    assert p.decide("shell", "touch x")[0] == "allow"
    p.add("shell(git push)", deny=True, persist=False)
    assert p.decide("shell", "git push origin main")[0] == "deny"
    p.mode = "plan"
    assert p.decide("shell", "touch x")[0] == "deny" and p.decide("shell", "ls")[0] == "allow"
    p.mode = "auto"
    assert Permissions(None, mode="auto").decide("shell", "touch x")[0] == "allow" and Permissions(None, mode="auto").decide("shell", "rm -rf ~")[0] == "deny"


def ctx_for(toy, **kw):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{}])
    ws = Workspace(cfg, llm)
    return ws, ToolContext(ws, MemoryManager(cfg), cfg, llm, **kw), default_registry()


def test_shell_tool_approval_and_verified_file_changes(toy):
    ws, ctx, reg = ctx_for(toy, perms=Permissions(None))
    listing = "dir pkg" if os.name == "nt" else "ls pkg"
    touch = "type nul > notes.txt" if os.name == "nt" else "touch notes.txt"
    other_touch = "type nul > other.txt" if os.name == "nt" else "touch other.txt"
    assert reg.call("shell", {"command": listing}, ctx).ok                                   # read-only: no prompt
    r = reg.call("shell", {"command": touch}, ctx)
    assert not r.ok and "NOT RUN" in r.output and not (ws.sb.path / "notes.txt").exists()     # needs approval, nobody to ask
    answers = iter(["y", "n"])
    ctx.perms.ask = lambda kind, cmd, where: next(answers)
    r = reg.call("shell", {"command": "echo hello > notes.txt"}, ctx)
    assert r.ok and "ACCEPTED (WEAK" in r.output and (ws.sb.path / "notes.txt").exists() and ws.commits
    assert not reg.call("shell", {"command": other_touch}, ctx).ok                       # user said no
    ws.close()


def test_shell_changes_that_fail_verification_are_rolled_back(toy):
    ws, ctx, reg = ctx_for(toy, perms=Permissions(None, mode="auto"))
    command = ("python -c \"from pathlib import Path; p=Path('pkg/core.py'); p.write_text(p.read_text().replace('return a - b', 'return a +'))\""
               if os.name == "nt" else "sed -i 's/return a - b/return a +/' pkg/core.py")
    r = reg.call("shell", {"command": command}, ctx)
    assert not r.ok and "rolled back" in r.output and "return a - b" in (ws.sb.path / "pkg/core.py").read_text() and not ws.commits
    ws.close()


def test_shell_nonzero_exit_rolls_back_partial_sandbox_changes(toy):
    ws, ctx, reg = ctx_for(toy, perms=Permissions(None, mode="auto"))
    command = f"\"{sys.executable}\" -c \"from pathlib import Path; Path('partial.txt').write_text('partial'); raise SystemExit(1)\""
    result = reg.call("shell", {"command": command}, ctx)
    assert not result.ok and "rolled back" in result.output
    assert not (ws.sb.path / "partial.txt").exists() and not ws.commits
    ws.close()


def test_shell_in_repo_needs_approval_and_marks_sandbox_stale(toy):
    ws, ctx, reg = ctx_for(toy, perms=Permissions(None))
    listing = "dir" if os.name == "nt" else "ls"
    touch = "type nul > real.txt" if os.name == "nt" else "touch real.txt"
    read = reg.call("shell", {"command": listing, "where": "repo"}, ctx)
    assert not read.ok and "NOT RUN" in read.output
    assert not reg.call("shell", {"command": touch, "where": "repo"}, ctx).ok and not (toy / "real.txt").exists()
    ctx.perms.mode = "auto"
    r = reg.call("shell", {"command": touch, "where": "repo"}, ctx)
    assert r.ok and (toy / "real.txt").exists() and ws.repo_dirty and "/sync" in r.output
    ws.close()


def test_plan_mode_blocks_edits(toy):
    ws, ctx, reg = ctx_for(toy, perms=Permissions(None, mode="plan"))
    assert not reg.call("edit", FIX, ctx).ok and not reg.call("write_file", {"path": "x.py", "content": "x=1\n"}, ctx).ok
    ws.close()


def test_write_file_creates_and_overwrites_with_verification(toy):
    ws, ctx, reg = ctx_for(toy, perms=Permissions(None))
    assert reg.call("write_file", {"path": "pkg/extra.py", "content": "def one():\n    return 1\n"}, ctx).ok
    assert reg.call("write_file", {"path": "pkg/extra.py", "content": "def one():\n    return 2\n"}, ctx).ok
    assert "return 2" in (ws.sb.path / "pkg/extra.py").read_text()
    assert not reg.call("write_file", {"path": "pkg/bad.py", "content": "def (:\n"}, ctx).ok       # syntax verifier rejects it
    ws.close()


def test_write_file_can_populate_existing_empty_file(toy):
    (toy / "pkg" / "empty.py").write_bytes(b"")
    ws, ctx, reg = ctx_for(toy, perms=Permissions(None))
    empty = ws.sb.path / "pkg" / "empty.py"
    result = reg.call("write_file", {"path": "pkg/empty.py", "content": 'VALUE = "λ"\n'}, ctx)
    assert result.ok and 'VALUE = "λ"' in empty.read_text(encoding="utf-8")
    ws.close()


def test_write_file_preserves_crlf_and_rejects_workspace_escape(toy):
    legacy = toy / "pkg" / "legacy.txt"
    legacy.write_bytes(b"OLD\r\n")
    ws, ctx, reg = ctx_for(toy, perms=Permissions(None))
    result = reg.call("write_file", {"path": "pkg/legacy.txt", "content": "NEW\n"}, ctx)
    assert result.ok and (ws.sb.path / "pkg" / "legacy.txt").read_bytes() == b"NEW\r\n"
    escaped = reg.call("write_file", {"path": "../outside.txt", "content": "SECRET\n"}, ctx)
    assert not escaped.ok and "outside the workspace" in escaped.output
    ws.close()


def test_run_tests_does_not_expand_invalid_paths_to_full_suite(toy, monkeypatch):
    ws, ctx, reg = ctx_for(toy)
    calls = []
    monkeypatch.setattr(builtin, "run", lambda *args, **kwargs: calls.append(args) or (0, "should not run"))
    result = reg.call("run_tests", {"paths": ["tests/does-not-exist.py"]}, ctx)
    assert not result.ok and "NOT RUN" in result.output and not calls
    result = reg.call("run_tests", {"paths": ["tests", "tests/does-not-exist.py"]}, ctx)
    assert not result.ok and "invalid" in result.output.lower() and not calls
    ws.close()


def test_code_execution_tools_require_permission(toy, monkeypatch):
    ws, ctx, reg = ctx_for(toy)
    calls = []
    from nsoh.core.input_broker import InteractiveResult
    monkeypatch.setattr(builtin, "run_interactive_python",
                        lambda *args, **kwargs: calls.append(args) or InteractiveResult(0, "ran"))
    from nsoh.utilities.shell import ShellResult
    monkeypatch.setattr(builtin, "run_shell",
                        lambda *args, **kwargs: calls.append(args) or ShellResult(0, "ran", 0.0))
    py = reg.call("python_eval", {"code": "print('ran')"}, ctx)
    tests = reg.call("run_tests", {"paths": ["tests"]}, ctx)
    assert not py.ok and "NOT RUN" in py.output
    assert not tests.ok and "NOT RUN" in tests.output
    assert calls == []

    ctx.perms = Permissions(None, mode="auto")
    assert reg.call("python_eval", {"code": "print('ran')"}, ctx).ok
    assert reg.call("run_tests", {"paths": ["tests"]}, ctx).ok
    asked = []
    ctx.perms = Permissions(None, ask=lambda kind, command, where: asked.append(kind) or "y")
    assert reg.call("python_eval", {"code": "print('ran')"}, ctx).ok
    assert reg.call("run_tests", {"paths": ["tests"]}, ctx).ok
    assert len(calls) == 4 and asked == ["python_eval", "run_tests"]
    ws.close()


def test_sensitive_paths_are_excluded_from_index_sandbox_and_file_tools(toy):
    (toy / ".env").write_text("API_KEY=not-for-the-agent\n")
    (toy / ".env.py").write_text("def leaked_secret():\n    return 'not-for-the-agent'\n")
    (toy / ".aws").mkdir()
    (toy / ".aws" / "credentials").write_text("secret\n")
    (toy / "private.txt").write_text("not-for-the-agent\n")
    (toy / "private.py").write_text("def hidden():\n    return 1\n")

    db_path = toy.parent / "sensitive-index.db"
    prior_index = Index(toy, db_path)
    prior_index.update()
    assert "private.py" in prior_index.files
    prior_index.close()
    direct_index = Index(toy, db_path, sensitive_excludes=["private.py"])
    direct_index.update()
    assert ".env.py" not in direct_index.files and "private.py" not in direct_index.files
    direct_index.close()

    (toy / ".nsoh" / "constitution.json").write_text(json.dumps({"sensitive_excludes": ["private.py", "private.txt"]}))
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{}])
    ws = Workspace(cfg, llm)
    assert not (ws.sb.path / ".env").exists()
    assert not (ws.sb.path / ".env.py").exists()
    assert not (ws.sb.path / ".aws").exists()
    assert not (ws.sb.path / "private.txt").exists()
    assert "private.py" not in ws.index.files

    # Defense in depth: tools still refuse sensitive paths if they appear after sandbox creation.
    (ws.sb.path / "private.txt").write_text("not-for-the-agent\n")
    ctx = ToolContext(ws, MemoryManager(cfg), cfg, llm, perms=Permissions(None, mode="auto"))
    reg = default_registry()
    assert "blocked sensitive path" in reg.call("read_file", {"path": "private.txt"}, ctx).output
    assert "not-for-the-agent" not in reg.call("grep", {"pattern": "not-for-the-agent", "glob": "*.txt"}, ctx).output
    assert "private.txt" not in reg.call("find_files", {"pattern": "private*"}, ctx).output
    assert "private.txt" not in reg.call("list_dir", {}, ctx).output
    assert not reg.call("write_file", {"path": "private.txt", "content": "new"}, ctx).ok
    assert not reg.call("edit", {"edits": [{"file": "private.txt", "search": "x", "replace": "y"}]}, ctx).ok
    ws.close()


def test_ask_user_and_recall_step_tools(toy):
    sess = Session()
    ws, ctx, reg = ctx_for(toy, ask=lambda q, opts: "blue", session=sess)
    assert "blue" in reg.call("ask_user", {"question": "colour?"}, ctx).output
    assert "no interactive user" in reg.call("ask_user", {"question": "x"}, ToolContext(ws, ctx.mem, ctx.cfg)).output
    sess.steps.append({"n": 3, "tool": "grep", "args": {}, "ok": True, "obs": "short", "display": "THE FULL OUTPUT " * 400, "thought": "", "secs": 0, "turn": 1})
    pages, part = "", 1
    while True:                                                    # v0.4: long outputs are served in pages, none is lost
        result = reg.call("recall_step", {"n": 3, "part": part}, ctx)
        assert result.ok, result.output
        out = result.output
        pages += out
        # Short outputs (including exactly PAGE_CHARS) are returned whole,
        # without pagination metadata. Longer outputs carry a next-page or end marker.
        if "end]" in out or "[page " not in out:
            break
        part += 1
        assert part <= 100, "recall_step pagination did not terminate"
    assert pages.count("THE FULL OUTPUT") == 400
    ws.close()


# ------------------------------------------------------------------ nothing truncated in the terminal
def test_ui_shows_actions_results_and_thoughts_in_full():
    out = io.StringIO()
    ui = Ui(out, color=False, live=False)
    big = "\n".join(f"line {i} " + "x" * 90 for i in range(300))
    thought = "because " * 120
    ui.on_event("action", {"n": 1, "tool": "write_file", "args": {"path": "a.py", "content": big}, "also": False, "thought": thought})
    from nsoh.core.agent import Step
    ui.on_event("step", {"step": Step(1, thought, "write_file", {}, True, "short model view", 1.2, display=big)})
    txt = out.getvalue()
    assert thought in txt and txt.count("line ") >= 600 and "line 299 " in txt and "chars]" not in txt and "…" not in txt.replace("=…", "")


def test_thought_streamer_extracts_across_chunks_and_escapes():
    st, got = ThoughtStreamer(), ""
    reply = json.dumps({"thought": "say \"hi\"\nthen é", "action": {"tool": "final", "args": {"thought": "NO"}}}, ensure_ascii=True)
    for i in range(0, len(reply), 3):
        got += st.feed(reply[i:i + 3])
    assert got == 'say "hi"\nthen é' and st.done


# ------------------------------------------------------------------ patch layer: /run and /apply cooperate
def run_orchestrator(toy):
    cfg = HarnessConfig.load(toy, n_samples=1)
    st = Subtask("t1", "fix add", "Fix add() so it returns the sum of a and b", symbols=["pkg/core.py::add"])
    return Orchestrator(cfg, ScriptedLLM([GOOD_EDIT]), log=lambda *_: None).run(st.goal, subtasks=[st])


def test_run_patch_is_visible_to_diff_apply_and_history(toy):
    rep = run_orchestrator(toy)
    cfg = HarnessConfig.load(toy)
    store = PatchStore(cfg)
    e = store.get("last")
    assert rep.ok and e.id == rep.run_id and not e.applied and e.files == ["pkg/core.py"] and e.counts == (1, 1)
    lines = iter(["/run-history", "/run-diff", "/patches", "/apply", "/run-apply", "/quit"])
    out = io.StringIO()
    Repl(cfg, ScriptedLLM([{}]), Telemetry(), out, lambda prompt="": next(lines), color=False).start(warm=False)
    text = out.getvalue()
    assert rep.run_id in text and "+    return a + b" in text and f"applied {rep.run_id}" in text and "already applied" in text
    assert "return a + b" in (toy / "pkg/core.py").read_text()                       # the real repo was changed by /apply
    assert PatchStore(cfg).runs()[0].applied


def test_apply_refuses_to_guess_when_two_patches_are_pending(toy):
    rep = run_orchestrator(toy)
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{}])
    ws = Workspace(cfg, llm)
    ws.try_edits([Edit("pkg/util.py", "return add(x, x)", "return add(x, 0) + x")], title="tweak double")
    pend = PatchStore(cfg, ws).pending()
    assert {e.id for e in pend} == {"agent", rep.run_id}
    out = io.StringIO()
    lines = iter(["/apply", "/quit"])
    Repl(cfg, llm, Telemetry(), out, lambda prompt="": next(lines), color=False, workspace=ws).start(warm=False)
    assert "2 patches are pending" in out.getvalue() and "return a - b" in (toy / "pkg/core.py").read_text()   # nothing applied
    ws.close()


def test_stale_run_patch_is_not_applied_and_explains(toy):
    rep = run_orchestrator(toy)
    (toy / "pkg/core.py").write_text((toy / "pkg/core.py").read_text().replace("return a - b", "return b - a"))
    store = PatchStore(HarnessConfig.load(toy))
    ok, msg = store.check(store.get(rep.run_id))
    assert not ok and msg


# ------------------------------------------------------------------ REPL niceties
def test_repl_bang_shell_mentions_and_session_commands(toy):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{"queries": ["add"]}, act("final", {"answer": "I read it"})])
    lines = iter(["!echo from-the-shell", "look at @pkg/core.py:1-3 please", "/mode plan", "/mode", "/allow pytest", "/permissions", "/sessions", "/expand 1", "/new", "/quit"])
    out = io.StringIO()
    Repl(cfg, llm, Telemetry(), out, lambda prompt="": next(lines), color=False).start(warm=False)
    text, user_prompt = out.getvalue(), llm.calls[1]["messages"][1]["content"]
    assert "from-the-shell" in text and "attached pkg/core.py:1-3" in text and "attached file: pkg/core.py lines 1-3" in user_prompt
    assert "plan: the agent is strictly read-only" in text and "shell(pytest)" in text and "new session" in text and "I read it" in text


def test_repl_shell_passthrough_timeout_is_capped_at_30_minutes(monkeypatch, toy):
    cfg = HarnessConfig.load(toy)
    repl = Repl(cfg, ScriptedLLM([]), Telemetry(), io.StringIO(), inp=lambda *_: "", color=False, live=False)
    seen = []

    def fake_run_shell(command, cwd, timeout, **kwargs):
        seen.append(timeout)
        return types.SimpleNamespace(rc=0)

    monkeypatch.setattr("nsoh.core.repl.run_shell", fake_run_shell)
    repl.shell_passthrough("echo test")
    assert seen == [1800]


def test_repl_resume_without_id_opens_interactive_session_picker(toy):
    cfg = HarnessConfig.load(toy)
    previous = Session.new(cfg.state_dir)
    previous.begin_turn("earlier task")
    previous.end_turn("earlier answer", "final", 1.0, [])
    current = Session.new(cfg.state_dir)
    current.save()  # empty sessions must not shift the displayed/resolved session numbers
    ws = Workspace(cfg, ScriptedLLM([{}]))
    out = io.StringIO()
    repl = Repl(cfg, ScriptedLLM([{}]), Telemetry(), out, lambda _: "1", color=False, workspace=ws,
                session=current, live=True)
    repl.cmd_resume([], "")
    assert repl.session.id == previous.id and "resumed" in out.getvalue()
    ws.close()


def test_ctx_command_identifies_last_request_and_loaded_window(toy):
    cfg = HarnessConfig.load(toy)
    tel = Telemetry()
    out = io.StringIO()
    session = Session.new(cfg.state_dir)
    repl = Repl(cfg, ScriptedLLM([{}]), tel, out, color=False, session=session)
    tel.record(CallStats(purpose="agent", model="gemma4:12b", prompt_tokens=1000, gen_tokens=200, num_ctx=8192))
    repl._state = lambda: {"loaded": True, "name": "gemma4:12b", "context_length": 4096}
    repl.cmd_ctx([], "")
    text = out.getvalue()
    assert "session total  1.2k tokens" in text and "1 model call)" in text
    assert "last request (gemma4:12b)" in text and "29.3%" in text
    assert "Ollama loaded window" in text and "Cumulative totals follow this session" in text


def test_ui_rejects_malformed_mandatory_events_without_crashing():
    out = io.StringIO()
    ui = Ui(out, color=False, live=False)
    ui.on_event("step", {})
    ui.on_event("unknown_optional_event", {"anything": True})
    text = out.getvalue()
    assert "invalid mandatory UI event step" in text
    assert "unknown_optional_event" not in text


def test_cumulative_usage_persists_when_a_session_is_resumed(tmp_path):
    session = Session.new(tmp_path)
    tel = Telemetry()
    tel.bind_session(session)
    tel.record(CallStats(model="m", prompt_tokens=1200, gen_tokens=300))
    tel.record(CallStats(model="m", prompt_tokens=800, gen_tokens=100, ok=False))
    session.save()
    resumed = Session.load(session.path)
    assert resumed.usage == {"calls": 2, "prompt_tokens": 2000, "gen_tokens": 400}
    other = Session.new(tmp_path)
    tel.bind_session(other)
    tel.record(CallStats(model="m", prompt_tokens=10, gen_tokens=5))
    assert other.usage == {"calls": 1, "prompt_tokens": 10, "gen_tokens": 5}
    assert resumed.usage["prompt_tokens"] == 2000


def test_complete_tool_output_is_kept_for_the_user_and_not_sent_partially(toy):
    ag, ws, mem, llm, ev = make(toy, [act("python_eval", {"code": "print('Z' * 20000)"}), act("final", {"answer": "ok"})])
    res = ag.run("print a lot")
    assert not res.ok and res.stopped == "context-overflow"
    assert len(res.steps[0].text) > 19000                         # the user (and session) get all of it
    assert len(llm.calls) == 1                                    # no second request is sent with a clipped history
    ws.close()


# ------------------------------------------------------------------ fix 1.3: classifier bypass shapes
CLASSIFIER_BYPASSES = [
    "ls & touch pwned", "ls &>out.txt", "ls &>>out.txt", "ls 2>out.txt", "cat a 1>out.txt", "ls >&out.txt", "cat <(touch x)",
    "diff a >(tee x)", "git stash", "git stash push", "git branch newname", "git tag v1", "git config user.name x",
    "git remote add o u", "git diff --output=x", "git log --output x", "git diff --out=x", "git grep -O touch foo",
    "git grep -Otouch foo", "git grep --open-files-in-pager=touch foo", "git diff --ext-diff", "sed -ni s/a/b/ f",
    "sed -n p f", "sed -e '1e touch x' f", "sed 'w out' f", "uniq a b", "tree -o out", "tree -ao out", "rg --pre ./x foo",
    "rg --pre=sh foo", "sort --compress-program=sh f", "sort -uo out f", "sort --out=f g", "git -c core.pager=sh log",
    "GIT_EXTERNAL_DIFF=x git diff", "ls 'unbalanced", "echo $(touch x)", "echo `touch x`", "ls\ntouch x", "(touch x)",
    "cat /etc/passwd", "cat ~/.ssh/id_rsa", "cat ../secret", "head -n1 --file=/etc/shadow", "printenv", "env",
]
CLASSIFIER_ORDINARY = [
    "grep -n \"a > b\" pkg/core.py", "grep 'x && y' f", "grep \"&\" f", "grep -rn 'a|b' pkg", "git log --oneline -n 5",
    "git diff HEAD~1 -- pkg", "git --no-pager log -3", "git show HEAD:pkg/core.py", "git grep -n foo", "sort -u f",
    "uniq -c f", "tree -L 2", "rg -n foo pkg", "find . -name '*.py'", "ls -la | head", "cat a; wc -l a", "pytest -x",
    "git status && git diff --stat",
]


@pytest.mark.parametrize("cmd", CLASSIFIER_BYPASSES)
def test_readonly_classifier_rejects_bypass_shapes(cmd):
    assert is_readonly(cmd, "sandbox") is False
    assert Permissions(None, mode="plan").decide("shell", cmd)[0] == "deny"


@pytest.mark.parametrize("cmd", CLASSIFIER_ORDINARY)
def test_readonly_classifier_keeps_ordinary_commands(cmd):
    assert is_readonly(cmd, "sandbox") is True
    assert Permissions(None, mode="plan").decide("shell", cmd)[0] == "allow"
