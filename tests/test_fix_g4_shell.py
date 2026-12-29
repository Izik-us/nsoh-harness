"""Group G4 fixes: shell runtime and isolation (fixes.md 3.1, 3.2, 12.20, 12.22, 12.23)."""
import os
import shutil
import sys
import textwrap
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import pytest

import nsoh.utilities.shell as shell_module
from nsoh.core.input_broker import run_interactive_python
from nsoh.core.workspace import Workspace
from nsoh.llm.client import ScriptedLLM
from nsoh.memory.manager import MemoryManager
from nsoh.tools import builtin
from nsoh.tools.builtin import default_registry
from nsoh.tools.registry import ToolContext
from nsoh.utilities import isolation
from nsoh.utilities.config import HarnessConfig
from nsoh.utilities.permissions import Permissions
from nsoh.utilities.shell import run_shell

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups and shells")


def _fake_bwrap(monkeypatch):
    monkeypatch.setattr(isolation, "capability", lambda: isolation.IsolationCapability(
        "bwrap", True, "test", executable="/usr/bin/bwrap"))


def _bwrap_functional() -> bool:
    # capability() runs a real probe through Bubblewrap and reports policy-only when it cannot sandbox.
    return os.name == "posix" and bool(shutil.which("bwrap")) and isolation.capability().mode == "bwrap"


# --- 3.1 -----------------------------------------------------------------------------------------------------

def test_bwrap_mounts_root_first_then_dev_proc_tmp_and_workdir(monkeypatch, tmp_path):
    _fake_bwrap(monkeypatch)
    argv, isolated = isolation.wrap_command("echo hi", tmp_path)
    assert isolated
    order = [argv.index(flag) for flag in ("--ro-bind", "--dev", "--proc", "--tmpfs", "--bind", "--chdir")]
    assert order == sorted(order)
    assert argv[argv.index("--tmpfs") + 1] == "/tmp"
    assert argv[-3:] == ["/bin/bash", "-c", "echo hi"]
    assert "-lc" not in argv


def test_firejail_and_sandbox_exec_do_not_hide_home_or_block_null_device(monkeypatch, tmp_path):
    monkeypatch.setattr(isolation, "capability", lambda: isolation.IsolationCapability(
        "firejail", True, "test", executable="/usr/bin/firejail"))
    argv, _ = isolation.wrap_command("echo hi", tmp_path)
    assert not any(a.startswith("--private=") for a in argv)
    assert f"--read-write={tmp_path.resolve()}" in argv and "-lc" not in argv
    monkeypatch.setattr(isolation, "capability", lambda: isolation.IsolationCapability(
        "sandbox-exec", True, "test", executable="/usr/bin/sandbox-exec"))
    argv, _ = isolation.wrap_command("echo hi", tmp_path)
    profile = argv[2]
    assert '(literal "/dev/null")' in profile and '"/private/tmp"' in profile
    assert "-lc" not in argv


def test_repo_mode_is_never_wrapped(monkeypatch, tmp_path):
    _fake_bwrap(monkeypatch)
    assert isolation.wrap_command("echo hi", tmp_path, mode="repo") == ("echo hi", False)

    def boom(*args, **kwargs):
        raise AssertionError("repo-mode commands must not be wrapped")

    monkeypatch.setattr(shell_module, "wrap_command", boom)
    result = run_shell(f'"{sys.executable}" -c "print(1)"', tmp_path, timeout=30, mode="repo")
    assert result.rc == 0 and result.output.strip() == "1"


def test_run_shell_preserves_argv_without_shell_reparsing(tmp_path):
    argument = str(tmp_path / "path with spaces")
    result = run_shell([sys.executable, "-c", "import sys; print(sys.argv[1])", argument],
                       tmp_path, timeout=30, mode="repo")
    assert result.rc == 0 and result.output.strip() == argument


def test_shell_tool_passes_where_to_run_shell(monkeypatch, tmp_path):
    seen = []

    def fake_run_shell(cmd, cwd, timeout, **kwargs):
        seen.append(kwargs.get("mode"))
        return shell_module.ShellResult(0, "ok", 0.0)

    monkeypatch.setattr(builtin, "run_shell", fake_run_shell)
    perms = SimpleNamespace(authorize=lambda *a: (True, "ok"))
    ws = SimpleNamespace(sb=SimpleNamespace(path=tmp_path), repo_dirty=False)
    cfg = SimpleNamespace(repo=tmp_path, shell_timeout=10)
    ctx = SimpleNamespace(perms=perms, ws=ws, cfg=cfg, emit=None, llm=None, ask_user=None, goal="",
                          session=None)
    monkeypatch.setattr(builtin, "_input_broker", lambda ctx, code="": SimpleNamespace(resolve=lambda *a, **k: None))
    builtin.shell({"command": "ls", "where": "repo"}, ctx)
    builtin.shell({"command": "ls", "where": "sandbox"}, ctx)
    assert seen == ["repo", "sandbox"]


def test_shell_and_test_timeouts_default_to_30_minutes(toy):
    cfg = HarnessConfig.load(toy)
    assert cfg.shell_timeout == 1800
    assert cfg.test_timeout == 1800


def test_capability_probes_bwrap_once_and_falls_back_to_policy_only(monkeypatch):
    calls = []

    def failing_run(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(isolation.os, "name", "posix")
    monkeypatch.setattr(isolation.shutil, "which", lambda name: "/fake/bwrap" if name == "bwrap" else None)
    monkeypatch.setattr(isolation.subprocess, "run", failing_run)
    monkeypatch.setattr(isolation, "_BWRAP_PROBE", {})
    first, second = isolation.capability(), isolation.capability()
    assert first.mode == second.mode == "policy-only" and not first.available
    assert "Bubblewrap" in first.description
    assert len(calls) == 1


@pytest.mark.skipif(not _bwrap_functional(), reason="Bubblewrap is not installed or cannot create a sandbox here")
def test_real_pytest_runs_through_bubblewrap_wrapper(tmp_path):
    assert isolation.capability().mode == "bwrap"
    work = tmp_path / "work"
    work.mkdir()
    (work / "test_sample.py").write_text(textwrap.dedent("""
        import os, subprocess, tempfile

        def test_null_device_and_temp_files(tmp_path):
            with open(os.devnull, "w") as sink:
                sink.write("discarded")
            subprocess.run(["echo", "x"], stdout=subprocess.DEVNULL, check=True)
            with tempfile.NamedTemporaryFile() as handle:
                handle.write(b"data")
            (tmp_path / "f.txt").write_text("ok")
    """))
    before = set(os.listdir(work))
    result = run_shell(f'"{sys.executable}" -m pytest -q -p no:cacheprovider test_sample.py', work, timeout=120)
    assert result.rc == 0, result.output
    assert "1 passed" in result.output
    null = run_shell("echo hello > /dev/null && echo written", work, timeout=30)
    assert null.rc == 0 and "written" in null.output
    # Temporary files live on a private tmpfs, not in the sandbox tree, and the root stays read-only.
    leftovers = set(os.listdir(work)) - before
    assert leftovers <= {"__pycache__"}, leftovers
    readonly = run_shell(f"touch {Path(sys.executable).parent / 'nsoh-should-not-exist'}", work, timeout=30)
    assert readonly.rc != 0


# --- 3.2 -----------------------------------------------------------------------------------------------------

def test_single_huge_line_does_not_exceed_memory_cap(tmp_path):
    command = f'"{sys.executable}" -c "import sys; sys.stdout.write(\'x\' * 60_000_000); sys.stdout.flush()"'
    tracemalloc.start()
    try:
        result = run_shell(command, tmp_path, timeout=60, max_bytes=1_000_000, isolate=False)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 10_000_000, peak
    assert "output exceeded 1000000 bytes" in result.output


@posix_only
def test_endless_output_is_stopped_at_the_cap(tmp_path):
    command = f'"{sys.executable}" -c "import sys\nwhile True: sys.stdout.write(\'y\' * 65536 + chr(10))"'
    started = time.monotonic()
    result = run_shell(command, tmp_path, timeout=60, max_bytes=500_000, isolate=False)
    assert time.monotonic() - started < 15
    assert not result.timed_out
    assert "output exceeded 500000 bytes" in result.output
    assert "stopped for exceeding" in result.output


@posix_only
def test_endless_output_is_stopped_at_the_cap_with_input_handler(tmp_path):
    command = f'"{sys.executable}" -c "import sys\nwhile True: sys.stdout.write(\'z\' * 4096)"'
    started = time.monotonic()
    result = run_shell(command, tmp_path, timeout=60, max_bytes=20_000, isolate=False,
                       input_handler=lambda prompt: None)
    assert time.monotonic() - started < 15
    assert not result.timed_out
    assert "output exceeded 20000 bytes" in result.output
    assert "stopped for exceeding" in result.output


# --- 12.20 ---------------------------------------------------------------------------------------------------

@posix_only
def test_interactive_python_timeout_kills_grandchildren(tmp_path):
    pid_file = tmp_path / "pid"
    code = textwrap.dedent(f"""
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open({str(pid_file)!r}, "w").write(str(child.pid))
        time.sleep(60)
    """)
    result = run_interactive_python(code, tmp_path, timeout=2)
    assert result.returncode == 124
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
            break
        # A killed grandchild is reparented and reaped by init; until then it may linger as a zombie.
        try:
            state = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1][0]
            if state == "Z":
                alive = False
                break
        except (OSError, IndexError):
            pass
        time.sleep(0.1)
    assert not alive


# --- 12.22 ---------------------------------------------------------------------------------------------------

def _ctx(toy):
    cfg = HarnessConfig.load(toy)
    llm = ScriptedLLM([{}])
    ws = Workspace(cfg, llm)
    return ws, ToolContext(ws, MemoryManager(cfg), cfg, llm, perms=Permissions(None, mode="auto")), default_registry()


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_execute_language_adopts_files_created_by_the_program(toy):
    (toy / "gen.js").write_text("require('fs').writeFileSync('generated.txt', 'hello\\n');\n")
    ws, ctx, reg = _ctx(toy)
    try:
        result = reg.call("execute_language", {"path": "gen.js"}, ctx)
        assert result.ok, result.output
        assert "generated.txt" in result.output and "committed" in result.output
        assert ws.sb.changed_files() == []
        assert (ws.sb.path / "generated.txt").exists() and ws.commits
    finally:
        ws.close()


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_execute_language_rolls_back_files_when_the_program_fails(toy):
    (toy / "gen.js").write_text("require('fs').writeFileSync('partial.txt', 'x');\nprocess.exit(3);\n")
    ws, ctx, reg = _ctx(toy)
    try:
        result = reg.call("execute_language", {"path": "gen.js"}, ctx)
        assert not result.ok
        assert "rolled back" in result.output
        assert ws.sb.changed_files() == [] and not (ws.sb.path / "partial.txt").exists()
        assert not ws.commits
    finally:
        ws.close()


# --- 12.23 ---------------------------------------------------------------------------------------------------

def _grep_ctx(root):
    ws = SimpleNamespace(sb=SimpleNamespace(path=root), con=SimpleNamespace(sensitive_excludes=()))
    return SimpleNamespace(ws=ws)


def test_grep_rejects_overlong_patterns(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    result = builtin.grep({"pattern": "a" * (builtin.GREP_MAX_PATTERN + 1)}, _grep_ctx(tmp_path))
    assert not result.ok and "pattern too long" in result.output


def test_grep_stops_searching_a_file_after_its_time_limit(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("x = 1\n" * 50)
    monkeypatch.setattr(builtin, "GREP_FILE_SECONDS", -1.0)
    result = builtin.grep({"pattern": "x"}, _grep_ctx(tmp_path))
    assert result.ok
    assert result.output.count("a.py:") == 1
    assert "skipped the rest of 1 file(s)" in result.output
