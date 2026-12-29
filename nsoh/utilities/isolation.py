"""Platform execution-isolation capability detection."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class IsolationCapability:
    mode: str
    available: bool
    description: str
    executable: str | None = None


_BWRAP_PROBE: dict[str, bool] = {}
_DUMMY_WRAPPER = (
    "import os,subprocess,sys;"
    "os.environ['NSOH_DUMMY_ISOLATION']='1';"
    "raise SystemExit(subprocess.call(sys.argv[1], shell=True))"
)


def _bwrap_works(executable: str) -> bool:
    """Run a trivial command through Bubblewrap once per executable and cache whether it worked."""
    if executable not in _BWRAP_PROBE:
        try:
            probe = subprocess.run(
                [executable, "--die-with-parent", "--unshare-all", "--ro-bind", "/", "/",
                 "--dev", "/dev", "--proc", "/proc", "/bin/sh", "-c", "echo ok >/dev/null"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, check=False,
            )
            _BWRAP_PROBE[executable] = probe.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _BWRAP_PROBE[executable] = False
    return _BWRAP_PROBE[executable]


def _temp_dirs() -> list[str]:
    """Temporary directories to replace with empty, writable tmpfs mounts inside the sandbox."""
    dirs = ["/tmp"]
    configured = os.path.realpath(tempfile.gettempdir())
    if configured not in dirs and configured != "/" and os.path.isdir(configured):
        dirs.append(configured)
    return dirs


def capability() -> IsolationCapability:
    if os.name == "nt":
        return IsolationCapability(
            "policy-only",
            False,
            "Windows has no built-in filesystem sandbox backend configured here; execution is restricted only by permission policy and working-directory controls",
        )
    bwrap = shutil.which("bwrap")
    if bwrap and _bwrap_works(bwrap):
        return IsolationCapability(
            "bwrap",
            True,
            "Bubblewrap can isolate the process mount namespace",
            executable=bwrap,
        )
    if bwrap:
        return IsolationCapability(
            "policy-only",
            False,
            "Bubblewrap is installed but could not create a sandbox here (user namespaces may be disabled); "
            "execution is restricted only by permission policy and working-directory controls",
        )
    if shutil.which("firejail"):
        return IsolationCapability(
            "firejail",
            True,
            "Firejail can provide filesystem and network isolation",
            executable=shutil.which("firejail"),
        )
    if shutil.which("sandbox-exec") and os.uname().sysname == "Darwin":
        return IsolationCapability(
            "sandbox-exec",
            True,
            "macOS sandbox profiles can restrict filesystem access",
            executable=shutil.which("sandbox-exec"),
        )
    return IsolationCapability(
        "policy-only",
        False,
        "No OS-level isolation backend found; execution is restricted only by permission policy and working-directory controls",
    )


def dummy_capability() -> IsolationCapability:
    """Return a test-only Windows backend that records the dummy wrapper path."""
    return IsolationCapability(
        "dummy",
        True,
        "Windows test-only dummy isolation backend; no OS-level isolation is enforced",
    )


_EXTRA_CREDENTIALS = (".gnupg", ".config/gh")


def _credential_masks(cwd: Path) -> list[str]:
    """Bubblewrap args that hide the user's credential directories (empty tmpfs) and files (/dev/null)."""
    from .sensitive import DEFAULT_SENSITIVE_EXCLUDES
    try:
        home = Path.home()
    except (KeyError, RuntimeError):
        return []
    args: list[str] = []
    for name in DEFAULT_SENSITIVE_EXCLUDES + _EXTRA_CREDENTIALS:
        if any(c in name for c in "*?["):
            continue
        p = home / name
        try:
            if not p.exists():
                continue
            p = p.resolve()
        except OSError:
            continue
        if cwd == p or p in cwd.parents:
            continue                     # never hide the working directory itself
        args += ["--tmpfs", str(p)] if p.is_dir() else ["--ro-bind", "/dev/null", str(p)]
    return args


def wrap_command(
    command: str,
    cwd: Path,
    mode: str = "sandbox",
    *,
    backend: IsolationCapability | None = None,
) -> tuple[list[str] | str, bool]:
    """Return a backend-specific argv or shell command plus whether it is isolated.

    Repository mode is never wrapped: those commands run in the user's real working tree only after explicit
    approval, and they may legitimately need the network (package installs, git fetch) or files outside it.
    """
    cap = backend or capability()
    if mode == "repo" or not cap.available:
        return command, False
    cwd = cwd.resolve()
    if cap.mode == "bwrap":
        # Order matters: later mounts are layered over earlier ones. The read-only root comes first, so the
        # fresh /dev and /proc, the empty writable temp directories and the writable working directory stay
        # usable on top of it.
        argv = [
            cap.executable or "bwrap",
            "--die-with-parent",
            "--unshare-all",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
        ]
        for temp_dir in _temp_dirs():
            argv += ["--tmpfs", temp_dir]
        argv += [
            "--bind", str(cwd), str(cwd),
            *_credential_masks(cwd),
            "--chdir", str(cwd),
            "/bin/bash", "-c", command,
        ]
        return argv, True
    if cap.mode == "dummy":
        return [sys.executable, "-c", _DUMMY_WRAPPER, command], True
    if cap.mode == "firejail":
        # Not --private=<cwd>: that replaces $HOME and hides virtual environments and tools installed there.
        # Keep the real filesystem visible but read-only, and make only the working directory writable.
        return [
            cap.executable or "firejail",
            "--quiet",
            "--net=none",
            "--private-tmp",
            "--read-only=/",
            "--read-write=" + str(cwd),
            "bash", "-c", command,
        ], True
    if cap.mode == "sandbox-exec":
        def literal(path: str) -> str:
            return path.replace("\\", "\\\\").replace('"', '\\"')

        profile = '(version 1)\n(allow default)\n(deny network*)\n'
        profile += '(deny file-write* (subpath "/"))\n'
        writable = [str(cwd), "/private/tmp", "/private/var/folders", os.path.realpath(tempfile.gettempdir())]
        for path in dict.fromkeys(writable):
            profile += f'(allow file-write* (subpath "{literal(path)}"))\n'
        # The blanket deny above also covers device nodes; redirections to the null device and terminal
        # descriptors must keep working.
        profile += '(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty")' \
                   ' (regex #"^/dev/fd/[0-9]+$"))\n'
        return ["sandbox-exec", "-p", profile, "bash", "-c", command], True
    return command, False
