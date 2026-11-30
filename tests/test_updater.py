import importlib.util
from pathlib import Path

import pytest

UPDATER_PATH = Path(__file__).resolve().parents[1] / "update_nsoh.py"
SPEC = importlib.util.spec_from_file_location("nsoh_update_test", UPDATER_PATH)
updater = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(updater)


def test_updater_rejects_paths_outside_root(tmp_path):
    with pytest.raises(ValueError, match="unsafe updater path"):
        updater.target_path(tmp_path, "../outside.py")
    with pytest.raises(ValueError, match="unsafe updater path"):
        updater.target_path(tmp_path, "C:/outside.py")
    with pytest.raises(ValueError, match="unsafe updater path"):
        updater.target_path(tmp_path, ".")


def test_updater_restores_files_after_partial_direct_install(tmp_path, monkeypatch):
    root = tmp_path / "install"
    package = root / "nsoh"
    package.mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname='nsoh'\n")
    (package / "__init__.py").write_text("__version__ = '0.3.0'\n")
    old_file = root / "old.txt"
    old_file.write_text("before\n")
    payload = {
        "files": {
            "old.txt": {"old_sha": updater.norm_sha(old_file.read_bytes()), "text": "after\n"},
            "new.txt": {"old_sha": None, "text": "new\n"},
        },
        "deleted": [],
        "patch": "",
    }
    monkeypatch.setattr(updater, "load", lambda: payload)
    real_atomic_write = updater.atomic_write
    writes = 0

    def fail_second_write(path, content):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError("injected write failure")
        real_atomic_write(path, content)

    monkeypatch.setattr(updater, "atomic_write", fail_second_write)
    monkeypatch.setattr("sys.argv", ["update_nsoh.py", "--root", str(root), "--no-install", "--no-tests"])
    with pytest.raises(SystemExit, match="original files restored"):
        updater.main()
    assert old_file.read_text() == "before\n"
    assert not (root / "new.txt").exists()
    assert list(root.glob(".nsoh-backup-*"))
