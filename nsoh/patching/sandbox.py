"""Disposable git sandbox: private copy of the repo + private git history for reset/diff/commit."""
from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from ..index.store import SKIP_DIRS
from ..sensitive import DEFAULT_SENSITIVE_EXCLUDES, is_git_metadata_path, is_sensitive_path
from ..textio import normalize_newlines, read_file, read_text, write_patch
from ..util import run

MAX_COPY_BYTES = 3_000_000


def _remove_readonly(func, path, _exc_info):
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    func(path)


class SandboxError(RuntimeError):
    pass


class Sandbox:
    def __init__(self, repo: Path, state_dir: Path, name: str, sensitive_excludes=None):
        if not name or name in (".", "..") or "/" in name or "\\" in name or Path(name).name != name:
            raise SandboxError(f"invalid sandbox name: {name!r}")
        self.repo, self.path = Path(repo), Path(state_dir) / "sandboxes" / name
        self.sensitive_excludes = tuple(dict.fromkeys(
            [*DEFAULT_SENSITIVE_EXCLUDES, *(sensitive_excludes or ())]
        ))
        self.skipped_big: list[str] = []
        self.skipped_symlinks: list[str] = []
        self.skipped_sensitive: list[str] = []
        self.base = ""
        self._empty_hooks_path: Path | None = None

    def _git(self, *args, check=True, exact=False) -> str:
        # Never let repository-controlled .git/config execute an fsmonitor program
        # or redirect hooks to scripts inside the disposable workspace.
        if self._empty_hooks_path is None:
            self._empty_hooks_path = Path(tempfile.mkdtemp(prefix="nsoh-empty-git-hooks-"))
        command = [
            "git",
            "-c", "core.fsmonitor=false",
            "-c", f"core.hooksPath={self._empty_hooks_path}",
            *args,
        ]
        rc, out = run(command, self.path, timeout=120, exact=exact)
        if check and rc != 0:
            raise SandboxError(f"git {' '.join(args)} failed: {out[:300]}")
        return out

    def create(self) -> "Sandbox":
        if shutil.which("git") is None:
            raise SandboxError("git is required for the sandbox")
        if self.path.exists() or self.path.is_symlink():
            raise SandboxError(f"sandbox path already exists; refusing to replace it: {self.path}")
        try:
            return self._create()
        except Exception:
            self.cleanup()
            raise

    def _create(self) -> "Sandbox":
        state_dir = self.path.parent.parent.resolve()   # never copy the harness's own state dir (any name)
        for dp, dn, fn in os.walk(self.repo):
            kept = []
            for d in dn:
                src_dir = Path(dp) / d
                rel = src_dir.relative_to(self.repo).as_posix()
                if src_dir.is_symlink():
                    self.skipped_symlinks.append(rel)
                elif is_sensitive_path(rel, self.sensitive_excludes):
                    self.skipped_sensitive.append(rel)
                elif d not in SKIP_DIRS and not d.endswith(".egg-info") and src_dir.resolve() != state_dir:
                    kept.append(d)
            dn[:] = kept
            out = self.path / Path(dp).relative_to(self.repo)
            out.mkdir(parents=True, exist_ok=True)
            for f in fn:
                src = Path(dp) / f
                try:
                    rel = src.relative_to(self.repo).as_posix()
                    if src.is_symlink():
                        self.skipped_symlinks.append(rel)
                        continue
                    if is_sensitive_path(rel, self.sensitive_excludes):
                        self.skipped_sensitive.append(rel)
                        continue
                    if src.stat().st_size > MAX_COPY_BYTES:
                        self.skipped_big.append(src.relative_to(self.repo).as_posix())
                        continue
                    shutil.copy2(src, out / f)
                except OSError as e:
                    raise SandboxError(f"unable to copy {src} into sandbox: {e}") from e
        self._git("init", "-q")
        self._git("config", "user.email", "nsoh@local")
        self._git("config", "user.name", "nsoh")
        for k, v in (("core.quotepath", "false"), ("core.autocrlf", "false"), ("core.safecrlf", "false"),
                     ("core.precomposeunicode", "false"), ("i18n.commitEncoding", "utf-8")):
            self._git("config", k, v, check=False)      # unicode filenames stay readable; CRLF files are not rewritten
        self._git("add", "-A", "--force")
        self._git("commit", "-qm", "base", "--no-gpg-sign", "--allow-empty")
        self.base = self.head()
        return self

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def reset(self):
        self._git("reset", "-q", "--hard", "HEAD")
        self._git("clean", "-fdqx")

    def stage(self):
        self._git("add", "-A")

    def diff(self) -> str:
        self.stage()
        files = self.changed_files()
        return self._git("diff", "--cached", "HEAD", "--", *files) if files else ""

    def changed_files(self) -> list[str]:
        self.stage()
        return [l for l in self._git("diff", "--cached", "--no-renames", "--name-only", "HEAD").split("\n")
                if l]

    def changes(self) -> dict[str, tuple[str | None, str | None]]:
        """file -> (old, new) for every changed file vs HEAD."""
        out = {}
        for f in self.changed_files():
            rc, old = run(["git", "show", f"HEAD:{f}"], self.path)
            p = self.path / f
            if f.casefold().endswith(".pyc") or "__pycache__" in Path(f).parts:
                out[f] = (None if rc != 0 else "<compiled bytecode>",
                          None if not p.exists() else "<compiled bytecode>")
                continue
            out[f] = (normalize_newlines(old) if rc == 0 else None, read_text(p) if p.exists() else None)
        return out

    def changed_ranges(self) -> dict[str, list[tuple[int, int]]]:
        self.stage()
        res: dict[str, list[tuple[int, int]]] = {}
        cur = None
        for l in self._git("diff", "--cached", "-U0", "HEAD").split("\n"):
            if l.startswith("+++ b/"):
                cur = l[6:]
                res.setdefault(cur, [])
            m = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", l)
            if m and cur:
                a, n = int(m.group(1)), int(m.group(2) or 1)
                res[cur].append((a, a + max(n, 1) - 1))
        return res

    def stash(self):
        self.stage()
        self._git("stash", "push", "-q", "--include-untracked", check=False)

    def unstash(self):
        self._git("stash", "pop", "-q", check=False)

    def commit(self, msg: str) -> str:
        self.stage()
        self._git("commit", "-qm", msg, "--no-gpg-sign", "--allow-empty")
        return self.head()

    def patch_since_base(self) -> str:
        return self._git("diff", self.base, "HEAD", exact=True)

    def cleanup(self):
        try:
            if self.path.is_symlink():
                raise SandboxError(f"refusing to remove sandbox symlink: {self.path}")
            if self.path.exists():
                try:
                    shutil.rmtree(self.path, onerror=_remove_readonly)
                except OSError as e:
                    raise SandboxError(f"unable to remove sandbox {self.path}: {e}") from e
        finally:
            if self._empty_hooks_path is not None:
                shutil.rmtree(self._empty_hooks_path, ignore_errors=True)
                self._empty_hooks_path = None


def adapt_patch_line_endings(repo: Path, patch: str) -> str:
    """Match each diff hunk's EOL to the existing destination file.

    Git emits LF patches even when a Windows working file is CRLF. Converting
    only hunk records (not diff headers or hunk coordinates) lets git apply
    match the file without --ignore-space-change, and preserves the file's
    existing newline convention rather than rewriting it.
    """
    import ast

    root = Path(repo).expanduser().resolve()

    def header_path(line: str, prefix: str) -> Path | None:
        value = line[len(prefix):].rstrip("\r\n").split("\t", 1)[0]
        if value.startswith('"'):
            try:
                value = ast.literal_eval(value)
            except (SyntaxError, ValueError):
                return None
        if value == "/dev/null":
            return None
        if value.startswith(("a/", "b/")):
            value = value[2:]
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts:
            return None
        return relative

    def destination_newline(section: str) -> str:
        headers = section.splitlines(keepends=True)
        old_header = next((line for line in headers if line.startswith("--- ")), None)
        new_header = next((line for line in headers if line.startswith("+++ ")), None)
        candidates = []
        if old_header:
            old_path = header_path(old_header, "--- ")
            if old_path is not None:
                candidates.append(old_path)
        if new_header:
            new_path = header_path(new_header, "+++ ")
            if new_path is not None and new_path not in candidates:
                candidates.append(new_path)

        for relative in candidates:
            candidate = root / relative
            try:
                if candidate.is_file() and candidate.resolve().is_relative_to(root):
                    return read_file(candidate).newline
            except OSError:
                continue
        return "\n"

    def convert_hunk_line(line: str, newline: str) -> str:
        if line.endswith("\r\n"):
            body, has_ending = line[:-2], True
        elif line.endswith(("\n", "\r")):
            body, has_ending = line[:-1], True
        else:
            body, has_ending = line, False
        if body.startswith("\\ No newline at end of file"):
            return body + ("\n" if has_ending else "")
        if body[:1] in (" ", "+", "-"):
            return body + (newline if has_ending else "")
        return line

    chunks = re.split(r"(?=^diff --git )", patch, flags=re.MULTILINE)
    prepared = []
    for chunk in chunks:
        if not chunk.startswith("diff --git "):
            prepared.append(chunk)
            continue
        newline = destination_newline(chunk)
        in_hunk = False
        converted = []
        for line in chunk.splitlines(keepends=True):
            if line.startswith("@@"):
                in_hunk = True
                converted.append(line)
            elif in_hunk:
                converted.append(convert_hunk_line(line, newline))
            else:
                converted.append(line)
        prepared.append("".join(converted))
    return "".join(prepared)


def _patch_paths(patch: str) -> list[Path]:
    """Extract all old/new file paths from unified and Git extended diff headers."""
    import ast
    import shlex

    paths: set[Path] = set()

    def add(raw: str):
        value = raw.strip().split("\t", 1)[0]
        if not value or value == "/dev/null":
            return
        if value.startswith('"'):
            try:
                value = ast.literal_eval(value)
            except (SyntaxError, ValueError):
                raise ValueError(f"cannot decode quoted patch path: {raw!r}") from None
        if value.startswith(("a/", "b/")):
            value = value[2:]
        value = str(value).replace("\\", "/")
        candidate = Path(value)
        if candidate.is_absolute() or ".." in candidate.parts or not candidate.parts:
            raise ValueError(f"unsafe path in patch header: {raw!r}")
        if is_git_metadata_path(value):
            raise ValueError(f"patches may not target Git metadata: {raw!r}")
        paths.add(candidate)

    for line in patch.splitlines():
        if line.startswith(("--- ", "+++ ")):
            add(line[4:])
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            add(line.split(" ", 2)[2])
        elif line.startswith("diff --git "):
            payload = line[len("diff --git "):]
            try:
                tokens = shlex.split(payload, posix=True)
            except ValueError:
                tokens = []
            if len(tokens) == 2:
                add(tokens[0])
                add(tokens[1])
            elif len(tokens) > 2:
                split_at = next((i for i, token in enumerate(tokens[1:], 1)
                                 if token.startswith("b/")), None)
                if split_at is not None:
                    add(" ".join(tokens[:split_at]))
                    add(" ".join(tokens[split_at:]))
    if not paths:
        raise ValueError("could not identify any target file paths in the patch headers")
    return sorted(paths, key=lambda path: path.as_posix())


def _content_snapshot(root: Path, paths: list[Path]) -> dict[str, str | None]:
    import hashlib

    snapshot: dict[str, str | None] = {}
    for relative in paths:
        target = root / relative
        parent = target.parent.resolve()
        try:
            parent.relative_to(root)
        except ValueError:
            raise ValueError(f"patch path escapes apply destination: {relative}") from None

        try:
            metadata = target.lstat()
        except FileNotFoundError:
            snapshot[relative.as_posix()] = None
            continue
        if stat.S_ISLNK(metadata.st_mode):
            raw = b"symlink:" + os.fsencode(os.readlink(target))
        elif stat.S_ISREG(metadata.st_mode):
            raw = target.read_bytes()
        else:
            raise ValueError(f"patch target is not a regular file: {relative}")
        # Include mode bits so a mode-only Git patch is not mistaken for a no-op.
        payload = f"{metadata.st_mode & 0o7777:o}:".encode("ascii") + raw
        snapshot[relative.as_posix()] = hashlib.sha256(payload).hexdigest()
    return snapshot


def apply_patch_to_repo(repo: Path, patch: str) -> tuple[bool, str]:
    """Apply a verified unified diff to any directory, Git checkout or not.

    Git's apply command does not require the destination to be a Git repository.
    We deliberately avoid --index/--cached so ordinary project folders work too.
    The reverse-check after application is the commit receipt: it proves the
    complete patch is now present in the destination. If that proof fails, try
    to reverse the patch before returning failure.
    """
    if not patch.strip():
        return False, "refusing to apply an empty patch"
    import os
    import tempfile

    root = Path(repo).expanduser().resolve()
    if not root.is_dir():
        return False, f"apply destination is not an existing directory: {root}"
    if shutil.which("git") is None:
        return False, "Git is required to apply unified patches; install Git and retry"

    fd, name = tempfile.mkstemp(suffix=".patch")
    os.close(fd)
    try:
        write_patch(name, adapt_patch_line_endings(root, patch))
        try:
            paths = _patch_paths(patch)
            before = _content_snapshot(root, paths)
        except (OSError, ValueError) as exc:
            return False, f"patch target inspection failed: {exc}"
        git = [
            "git", "-c", "core.quotepath=false",
            "-c", "core.autocrlf=false", "-c", "core.safecrlf=false",
        ]
        # Prevent Git from discovering an enclosing repository above this
        # destination. Git apply otherwise ignores paths outside that repo root.
        git_env = {"GIT_CEILING_DIRECTORIES": str(root.parent.resolve())}
        rc, out = run([*git, "apply", "--check", name], root, env=git_env, exact=True)
        if rc != 0:
            return False, f"patch preflight failed in {root}: {out.strip()}"

        rc, out = run([*git, "apply", name], root, env=git_env, exact=True)
        if rc != 0:
            return False, f"patch application failed in {root}: {out.strip()}"

        try:
            after = _content_snapshot(root, paths)
        except (OSError, ValueError) as exc:
            rollback_rc, rollback_out = run([*git, "apply", "--reverse", name], root,
                                            env=git_env, exact=True)
            rollback = "rollback succeeded" if rollback_rc == 0 else f"ROLLBACK FAILED: {rollback_out.strip()}"
            return False, f"patch post-apply content inspection failed: {exc}; {rollback}"
        if before == after:
            return False, f"patch touched no files in {root}; destination contents are unchanged"

        # A reverse --check is a secondary check, not proof that the destination changed.
        rc, verify = run([*git, "apply", "--reverse", "--check", name], root,
                         env=git_env, exact=True)
        if rc != 0:
            rollback_rc, rollback_out = run([*git, "apply", "--reverse", name], root,
                                            env=git_env, exact=True)
            rollback = "rollback succeeded" if rollback_rc == 0 else f"ROLLBACK FAILED: {rollback_out.strip()}"
            return False, (
                f"post-apply verification failed in {root}; {rollback}. "
                f"verification: {verify.strip()}"
            )

        return True, f"applied to {root}; destination content changed and reverse-check passed"
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass
