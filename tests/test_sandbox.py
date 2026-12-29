import os
import shutil

import pytest

from nsoh.patching.sandbox import Sandbox, SandboxError
from nsoh.utilities.config import HarnessConfig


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
