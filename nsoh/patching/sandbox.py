"""Disposable git sandbox: private copy of the repo + private git history for reset/diff/commit."""
from __future__ import annotations

import os
import re
import shutil
import stat
from pathlib import Path

from ..index.store import SKIP_DIRS
from ..utilities.sensitive import DEFAULT_SENSITIVE_EXCLUDES, is_sensitive_path
from ..utilities.textio import normalize_newlines, read_file, read_text, write_patch
from ..utilities.util import run, run_split

MAX_COPY_BYTES = 3_000_000

# Every git call in a sandbox ignores the file-system monitor and hooks configured in its .git directory, so a
# tampered config cannot start a program (the edit tools refuse .git paths too; this is the second layer).
SAFE_GIT_CONFIG = ("-c", "core.fsmonitor=", "-c", f"core.hooksPath={os.devnull}")
OWNER_SUFFIX = ".owner"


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

    @property
    def owner_file(self) -> Path:
        return self.path.parent / f"{self.path.name}{OWNER_SUFFIX}"

    def _git(self, *args, check=True, exact=False) -> str:
        rc, out = run(["git", *SAFE_GIT_CONFIG, *args], self.path, timeout=120, exact=exact)
        if check and rc != 0:
            raise SandboxError(f"git {' '.join(args)} failed: {out[:300]}")
        return out

    def create(self) -> "Sandbox":
        if shutil.which("git") is None:
            raise SandboxError("git is required for the sandbox")
        if self.path.exists() or self.path.is_symlink():
            raise SandboxError(f"sandbox path already exists; refusing to replace it: {self.path}")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_owner_file(self.owner_file)        # lets a later process remove this sandbox if we die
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
                elif d.casefold() == ".git":                # git metadata: never copied, not worth a note
                    continue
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
                    if f.casefold() == ".git":              # a worktree/submodule pointer file is never copied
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
        # --force: the repository's git-ignored files that were copied in are tracked too, so an edit to one is
        # visible to the verifiers and in the patch, and reset restores it.
        self._git("add", "-A", "--force")
        self._git("commit", "-qm", "base", "--no-gpg-sign", "--allow-empty")
        self.base = self.head()
        return self

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def reset(self):
        self._git("reset", "-q", "--hard", "HEAD")
        self._git("clean", "-fdxq")            # -x: files the repo's .gitignore hides are removed too

    def stage(self):
        self._git("add", "-A")

    def track(self, paths) -> None:
        """Stage files even if the repository's .gitignore hides them (new files written by the edit tools)."""
        paths = [str(p) for p in paths if str(p)]
        if paths:
            self._git("add", "--force", "--", *paths, check=False)

    def diff(self) -> str:
        self.stage()
        files = self.changed_files()
        return self._git("diff", "--cached", "--no-renames", "HEAD", "--", *files) if files else ""

    def changed_files(self) -> list[str]:
        self.stage()
        # no rename detection: a rename is a deletion plus an addition, so verifiers see the deleted side;
        # compiled bytecode is listed too (the scope check rejects it) rather than silently dropped
        return [l for l in self._git("diff", "--cached", "--no-renames", "--name-only", "HEAD").split("\n") if l]

    def changes(self) -> dict[str, tuple[str | None, str | None]]:
        """file -> (old, new) for every changed file vs HEAD."""
        out = {}
        for f in self.changed_files():
            rc, old = run(["git", *SAFE_GIT_CONFIG, "show", f"HEAD:{f}"], self.path)
            p = self.path / f
            out[f] = (normalize_newlines(old) if rc == 0 else None, read_text(p) if p.exists() else None)
        return out

    def changed_ranges(self) -> dict[str, list[tuple[int, int]]]:
        self.stage()
        res: dict[str, list[tuple[int, int]]] = {}
        cur = None
        for l in self._git("diff", "--cached", "--no-renames", "-U0", "HEAD").split("\n"):
            if l.startswith("+++ b/"):
                cur = l[6:].rstrip("\t")       # git appends a tab to names containing spaces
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
        if self.path.is_symlink():
            raise SandboxError(f"refusing to remove sandbox symlink: {self.path}")
        if self.path.exists():
            try:
                shutil.rmtree(self.path, onerror=_remove_readonly)
            except OSError as e:
                raise SandboxError(f"unable to remove sandbox {self.path}: {e}") from e
        try:
            self.owner_file.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def write_owner_file(path: Path) -> None:
    import json
    import socket
    path.write_text(json.dumps({"pid": os.getpid(), "host": socket.gethostname()}), encoding="utf-8")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":                         # os.kill(pid, 0) would TERMINATE the process on Windows
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5                    # access denied: it exists
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259                               # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def sweep_stale_sandboxes(state_dir: Path, include_unowned: bool = False) -> list[str]:
    """Remove sandboxes whose owning process (recorded in <name>.owner) no longer exists on this host.
    Sandboxes without an owner file (made by an older version, or by a process killed before it wrote one) are
    removed only when include_unowned is set (`nsoh clean`). Returns the removed sandbox names."""
    import json
    import socket

    root = Path(state_dir) / "sandboxes"
    if not root.is_dir():
        return []
    host, removed = socket.gethostname(), []
    for entry in sorted(root.iterdir()):
        if entry.name.endswith(OWNER_SUFFIX):
            sandbox = root / entry.name[:-len(OWNER_SUFFIX)]
            if not sandbox.exists() and not sandbox.is_symlink():
                try:                                                # orphaned owner file
                    meta = json.loads(entry.read_text(encoding="utf-8"))
                    if isinstance(meta, dict) and meta.get("host") == host and not _pid_alive(int(meta.get("pid", 0))):
                        entry.unlink()
                except (OSError, ValueError, TypeError):
                    pass
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        owner = root / f"{entry.name}{OWNER_SUFFIX}"
        try:
            meta = json.loads(owner.read_text(encoding="utf-8"))
        except FileNotFoundError:
            meta = None
        except (OSError, ValueError):
            meta = {}
        if meta is None:
            stale = include_unowned
        elif not isinstance(meta, dict):
            stale = include_unowned
        else:
            try:
                pid = int(meta.get("pid", 0))
            except (TypeError, ValueError):
                pid = 0
            stale = (meta.get("host") == host and pid != os.getpid() and not _pid_alive(pid)) or \
                (include_unowned and not pid)
        if not stale:
            continue
        try:
            shutil.rmtree(entry, onerror=_remove_readonly)
        except OSError:
            continue
        try:
            owner.unlink()
        except OSError:
            pass
        removed.append(entry.name)
    return removed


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

    def convert_section(section: str) -> str:
        newline = destination_newline(section)
        converted = []
        in_hunk = False
        for line in section.splitlines(keepends=True):
            if line.startswith("@@"):
                in_hunk = True
                converted.append(line)
            elif in_hunk:
                converted.append(convert_hunk_line(line, newline))
            else:
                converted.append(line)
        return "".join(converted)

    chunks = re.split(r"(?=^diff --git )", patch, flags=re.MULTILINE)
    if not any(chunk.startswith("diff --git ") for chunk in chunks):
        sections = re.split(r"(?=^--- .*\r?\n\+\+\+ .*(?:\r?\n|$))", patch, flags=re.MULTILINE)
        return "".join(convert_section(section) for section in sections)

    prepared = []
    for chunk in chunks:
        if not chunk.startswith("diff --git "):
            prepared.append(chunk)
            continue
        prepared.append(convert_section(chunk))
    return "".join(prepared)


def _unquote_patch_path(value: str) -> str | None:
    import ast

    value = value.rstrip("\r\n")
    if value.startswith('"'):
        try:
            value = ast.literal_eval(value)
        except (SyntaxError, ValueError):
            return None
        if isinstance(value, bytes):
            value = value.decode("utf-8", "surrogateescape")
    else:
        value = value.split("\t", 1)[0]
    return value


def patch_paths(patch: str) -> list[str]:
    """Every repository-relative path a unified git diff names (old and new side, renames and copies)."""
    found: list[str] = []

    def add(value: str | None, strip_prefix: bool):
        if not value or value == "/dev/null":
            return
        if strip_prefix and value.startswith(("a/", "b/")):
            value = value[2:]
        rel = Path(value)
        if value and not rel.is_absolute() and ".." not in rel.parts and value not in found:
            found.append(value)

    chunks = re.split(r"(?=^diff --git )", patch, flags=re.MULTILINE)
    if not any(chunk.startswith("diff --git ") for chunk in chunks):
        sections = re.split(r"(?=^--- .*\r?\n\+\+\+ .*(?:\r?\n|$))", patch, flags=re.MULTILINE)
        for section in sections:
            for line in section.splitlines():
                if line.startswith("@@"):
                    break
                for prefix in ("--- ", "+++ "):
                    if line.startswith(prefix):
                        add(_unquote_patch_path(line[len(prefix):]), True)
        return found

    for chunk in chunks:
        if not chunk.startswith("diff --git "):
            continue
        named = False
        for line in chunk.splitlines():
            if line.startswith("@@"):
                break
            for prefix, strip in (("--- ", True), ("+++ ", True), ("rename from ", False), ("rename to ", False),
                                  ("copy from ", False), ("copy to ", False)):
                if line.startswith(prefix):
                    add(_unquote_patch_path(line[len(prefix):]), strip)
                    named = True
        if not named:                                   # mode-only or binary change: only the diff --git line
            m = re.match(r"diff --git a/(.+) b/(.+)$", chunk.splitlines()[0])
            if m:
                add(m.group(1), False)
                add(m.group(2), False)
    return found


def _fingerprint(root: Path, paths: list[str]) -> dict:
    import hashlib

    out = {}
    for rel in paths:
        p = root / rel
        try:
            if p.is_symlink():
                out[rel] = ("link", os.readlink(p))
            elif p.is_file():
                out[rel] = ("file", p.stat().st_mode, hashlib.sha256(p.read_bytes()).hexdigest())
            elif p.exists():
                out[rel] = ("other", p.stat().st_mode)
            else:
                out[rel] = None
        except OSError as e:
            out[rel] = ("error", str(e))
    return out


def git_apply_env(root: Path) -> dict:
    """Environment for `git apply` in a destination folder: never discover a repository ABOVE the folder (a project
    nested inside another repository would otherwise get every path silently skipped)."""
    root = Path(root).expanduser().resolve()
    return {"GIT_CEILING_DIRECTORIES": str(root.parent)}


def apply_patch_to_repo(repo: Path, patch: str) -> tuple[bool, str]:
    """Apply a verified unified diff to any directory, Git checkout or not.

    Git's apply command does not require the destination to be a Git repository.
    We deliberately avoid --index/--cached so ordinary project folders work too.
    Success is proved by the content of the named files actually changing; the
    reverse-check after application is a secondary receipt that the complete
    patch is present. If either proof fails, try to reverse the patch before
    returning failure.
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
        git = [
            "git", "-c", "core.quotepath=false",
            "-c", "core.autocrlf=false", "-c", "core.safecrlf=false",
        ]
        env = git_apply_env(root)

        def git_apply(*args) -> tuple[int, str]:
            rc, out, err = run_split([*git, "apply", *args, name], root, env=env)
            return rc, (out + err)

        rc, out = git_apply("--check")
        if rc != 0:
            return False, f"patch preflight failed in {root}: {out.strip()}"

        paths = patch_paths(patch)
        before = _fingerprint(root, paths)
        rc, out = git_apply()
        if rc != 0:
            return False, f"patch application failed in {root}: {out.strip()}"
        if not paths or _fingerprint(root, paths) == before:
            return False, (f"the patch touched no files in {root} (git reported success but nothing changed); "
                           f"nothing was applied. {out.strip()}").strip()

        # A reverse --check succeeds only when the complete patch is present.
        rc, verify = git_apply("--reverse", "--check")
        if rc != 0:
            rollback_rc, rollback_out = git_apply("--reverse")
            rollback = "rollback succeeded" if rollback_rc == 0 else f"ROLLBACK FAILED: {rollback_out.strip()}"
            return False, (
                f"post-apply verification failed in {root}; {rollback}. "
                f"verification: {verify.strip()}"
            )

        return True, f"applied to {root}; file contents changed and reverse-check verified the complete patch"
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass
