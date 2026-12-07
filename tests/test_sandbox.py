import os
import shutil
from pathlib import Path

import pytest

from nsoh.config import HarnessConfig
from nsoh.patching.sandbox import Sandbox, SandboxError


def test_custom_state_dir_is_not_copied_recursively(toy):
    cfg = HarnessConfig.load(toy, state_dirname=".custom_state")
    sb = Sandbox(toy, cfg.state_dir, "r").create()
    assert (sb.path / "pkg" / "core.py").exists()
    assert not (sb.path / ".custom_state").exists()
    sb.cleanup()


def test_existing_sandbox_is_not_deleted_or_reused(toy):
    cfg = HarnessConfig.load(toy)
    sb = Sandbox(toy, cfg.state_dir, "existing")
    sb.path.mkdir(parents=True)
    marker = sb.path / "keep.txt"
    marker.write_text("existing work")
    with pytest.raises(SandboxError, match="refusing to replace"):
        sb.create()
    assert marker.read_text() == "existing work"


@pytest.mark.parametrize("name", ["..", "../outside", "C:\\outside"])
def test_sandbox_rejects_names_outside_state_dir(toy, name):
    cfg = HarnessConfig.load(toy)
    with pytest.raises(SandboxError, match="invalid sandbox name"):
        Sandbox(toy, cfg.state_dir, name)


def test_sandbox_copy_failure_is_reported_and_cleaned(toy, monkeypatch):
    cfg = HarnessConfig.load(toy)
    sb = Sandbox(toy, cfg.state_dir, "copy-failure")

    def fail_copy(*args, **kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr(shutil, "copy2", fail_copy)
    with pytest.raises(SandboxError, match="unable to copy"):
        sb.create()
    assert not sb.path.exists()


def test_sandbox_does_not_follow_symlink_files(toy, tmp_path):
    cfg = HarnessConfig.load(toy)
    external = tmp_path / "outside.txt"
    external.write_text("external content")
    link = toy / "external-link.txt"
    try:
        os.symlink(external, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not supported")
    try:
        sb = Sandbox(toy, cfg.state_dir, "symlink").create()
        assert not (sb.path / link.name).exists()
        assert link.name in sb.skipped_symlinks
        sb.cleanup()
    finally:
        link.unlink(missing_ok=True)


@pytest.mark.skipif(os.name != "posix", reason="POSIX hook scripts are used for this integration test")
def test_sandbox_git_ignores_workspace_fsmonitor_and_hooks(toy, tmp_path):
    cfg = HarnessConfig.load(toy)
    sb = Sandbox(toy, cfg.state_dir, "git-config-hardening").create()
    fsmonitor_marker = tmp_path / "fsmonitor-ran"
    hook_marker = tmp_path / "hook-ran"
    fsmonitor = tmp_path / "fsmonitor.sh"
    fsmonitor.write_text(
        "#!/bin/sh\n"
        + f"printf 'token\\n'; touch '{fsmonitor_marker}'\n",
        encoding="utf-8",
    )
    fsmonitor.chmod(0o755)
    try:
        # Simulate a workspace .git/config edited directly, bypassing NSOH's path tools.
        sb._git("config", "core.fsmonitor", str(fsmonitor))
        sb._git("status")
        assert not fsmonitor_marker.exists(), "workspace-controlled fsmonitor command was executed"

        # Hooks in the workspace's .git/hooks must also remain inert.
        hook = sb.path / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(
            "#!/bin/sh\n"
            + f"touch '{hook_marker}'\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        sb._git("commit", "--allow-empty", "-m", "hook probe")
        assert not hook_marker.exists(), "workspace-controlled Git hook was executed"
    finally:
        sb.cleanup()


def test_bwrap_hides_existing_home_credential_directories(tmp_path, monkeypatch):
    import nsoh.isolation as isolation

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    cwd.mkdir()
    hidden = [
        home / ".ssh",
        home / ".aws",
        home / ".azure",
        home / ".kube",
        home / ".docker",
        home / ".config" / "gcloud",
    ]
    for directory in hidden:
        directory.mkdir(parents=True)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(
        isolation,
        "capability",
        lambda: isolation.IsolationCapability("bwrap", True, "test bubblewrap", "/usr/bin/bwrap"),
    )

    command, isolated = isolation.wrap_command("printf safe", cwd)

    assert isolated
    assert isinstance(command, list)
    masks = [command[i + 1] for i, arg in enumerate(command[:-1])
             if arg == "--tmpfs"]
    assert set(map(str, hidden)) <= set(masks)
    assert command.index("--tmpfs") < command.index("/bin/bash")


def test_bwrap_does_not_add_masks_for_missing_credential_directories(tmp_path, monkeypatch):
    import nsoh.isolation as isolation

    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(
        isolation,
        "capability",
        lambda: isolation.IsolationCapability("bwrap", True, "test bubblewrap", "/usr/bin/bwrap"),
    )

    command, isolated = isolation.wrap_command("printf safe", cwd)

    assert isolated
    assert "--tmpfs" not in command
