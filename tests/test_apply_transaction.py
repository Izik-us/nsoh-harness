from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from nsoh.patches import PatchEntry, PatchStore
from nsoh.patching.sandbox import apply_patch_to_repo


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def test_apply_patch_updates_plain_directory_without_git_repo(tmp_path):
    destination = tmp_path / "project"
    destination.mkdir()
    (destination / "app.py").write_bytes(b"value = 1\n")
    patch = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-value = 1\n"
        "+value = 2\n"
    )

    ok, message = apply_patch_to_repo(destination, patch)

    assert ok, message
    assert (destination / "app.py").read_bytes() == b"value = 2\n"
    assert not (destination / ".git").exists()
    assert str(destination.resolve()) in message


def test_apply_patch_creates_new_file_and_parent_directories(tmp_path):
    patch = (
        "diff --git a/src/new.py b/src/new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/src/new.py\n"
        "@@ -0,0 +1 @@\n"
        "+print('created')\n"
    )

    ok, message = apply_patch_to_repo(tmp_path, patch)

    assert ok, message
    assert (tmp_path / "src" / "new.py").read_text(encoding="utf-8") == "print('created')\n"


def test_apply_patch_deletes_file_in_plain_directory(tmp_path):
    target = tmp_path / "remove.txt"
    target.write_bytes(b"remove me\n")
    patch = (
        "diff --git a/remove.txt b/remove.txt\n"
        "deleted file mode 100644\n"
        "--- a/remove.txt\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-remove me\n"
    )

    ok, message = apply_patch_to_repo(tmp_path, patch)

    assert ok, message
    assert not target.exists()


def test_apply_patch_rejects_missing_destination(tmp_path):
    missing = tmp_path / "missing"
    ok, message = apply_patch_to_repo(missing, "diff --git a/a b/a\n")

    assert not ok
    assert "not an existing directory" in message


def test_apply_patch_refuses_empty_patch(tmp_path):
    ok, message = apply_patch_to_repo(tmp_path, "  \n")

    assert not ok
    assert "empty patch" in message


def test_apply_patch_updates_crlf_file_without_changing_newline_style(tmp_path):
    destination = tmp_path / "project"
    destination.mkdir()
    target = destination / "app.py"
    target.write_bytes(b"value = 1\r\n")
    patch = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-value = 1\n"
        "+value = 2\n"
    )

    ok, message = apply_patch_to_repo(destination, patch)

    assert ok, message
    assert target.read_bytes() == b"value = 2\r\n"


def test_apply_patch_deletes_crlf_file_in_plain_directory(tmp_path):
    target = tmp_path / "remove.txt"
    target.write_bytes(b"remove me\r\n")
    patch = (
        "diff --git a/remove.txt b/remove.txt\n"
        "deleted file mode 100644\n"
        "--- a/remove.txt\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-remove me\n"
    )

    ok, message = apply_patch_to_repo(tmp_path, patch)

    assert ok, message
    assert not target.exists()


def test_patch_store_preflight_accepts_lf_patch_for_crlf_target(tmp_path):
    target = tmp_path / "app.py"
    target.write_bytes(b"value = 1\r\n")
    patch = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-value = 1\n"
        "+value = 2\n"
    )
    store = PatchStore(SimpleNamespace(repo=tmp_path, state_dir=tmp_path))
    entry = PatchEntry("crlf-check", "run", "CRLF preflight", patch, 0.0)

    ok, message = store.check(entry)

    assert ok, message
    assert target.read_bytes() == b"value = 1\r\n"


def test_apply_patch_works_when_destination_is_nested_in_an_outer_git_repo(tmp_path):
    outer = tmp_path / "outer"
    destination = outer / "project"
    destination.mkdir(parents=True)
    target = destination / "app.py"
    target.write_bytes(b"value = 1\n")

    subprocess.run(["git", "init", "-q"], cwd=outer, check=True)
    _git(outer, "config", "user.email", "nsoh-tests@example.invalid")
    _git(outer, "config", "user.name", "NSOH tests")
    _git(outer, "add", "-A")
    _git(outer, "commit", "-qm", "outer baseline")

    patch = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-value = 1\n"
        "+value = 2\n"
    )

    store = PatchStore(SimpleNamespace(repo=destination, state_dir=tmp_path))
    entry = PatchEntry("nested-check", "run", "nested repository", patch, 0.0)
    checked, check_message = store.check(entry)
    assert checked, check_message

    ok, message = apply_patch_to_repo(destination, patch)

    assert ok, message
    assert target.read_bytes() == b"value = 2\n"


def test_apply_patch_rejects_a_content_noop_and_preserves_target(tmp_path):
    target = tmp_path / "app.py"
    target.write_bytes(b"value = 1\n")
    patch = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-value = 1\n"
        "+value = 1\n"
    )

    ok, message = apply_patch_to_repo(tmp_path, patch)

    assert not ok
    assert "touched no files" in message.lower()
    assert target.read_bytes() == b"value = 1\n"


def test_noop_run_patch_does_not_mark_run_applied_or_drop_agent_commits(tmp_path):
    target = tmp_path / "app.py"
    target.write_bytes(b"value = 1\n")
    patch = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1 +1 @@\n"
        "-value = 1\n"
        "+value = 1\n"
    )
    workspace = SimpleNamespace(commits=["verified agent edit"], applied_hash=None)
    store = PatchStore(
        SimpleNamespace(repo=tmp_path, state_dir=tmp_path),
        ws=workspace,
    )
    entry = PatchEntry("noop-run", "run", "no-op run", patch, 0.0)

    ok, message = store.apply(entry)

    assert not ok and "touched no files" in message.lower()
    assert workspace.commits == ["verified agent edit"]
    assert workspace.applied_hash is None
    assert not entry.applied
    assert target.read_bytes() == b"value = 1\n"
