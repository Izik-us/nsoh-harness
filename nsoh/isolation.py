"""Platform execution-isolation capability detection."""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class IsolationCapability:
    mode: str
    available: bool
    description: str
    executable: str | None = None


def capability() -> IsolationCapability:
    if os.name == "nt":
        return IsolationCapability(
            "policy-only",
            False,
            "Windows has no built-in filesystem sandbox backend configured here; execution is restricted only by permission policy and working-directory controls",
        )
    if shutil.which("bwrap"):
        return IsolationCapability(
            "bwrap",
            True,
            "Bubblewrap can isolate the process mount namespace",
            executable=shutil.which("bwrap"),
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


def wrap_command(command: str, cwd: Path, mode: str = "sandbox") -> tuple[list[str] | str, bool]:
    """Return a backend-specific argv or shell command plus whether it is isolated."""
    cap = capability()
    if mode == "repo" or not cap.available:
        return command, False
    cwd = cwd.resolve()
    if cap.mode == "bwrap":
        args = [
            cap.executable or "bwrap",
            "--die-with-parent",
            "--unshare-all",
            "--proc", "/proc",
            "--dev", "/dev",
            "--ro-bind", "/", "/",
            "--bind", str(cwd), str(cwd),
        ]
        # Mask existing credential stores with private empty tmpfs mounts.
        # The workspace bind comes first, so a later credential mask cannot
        # be accidentally undone by the working-directory mount.
        home = Path.home()
        credential_dirs = (
            ".ssh", ".aws", ".azure", ".kube", ".docker", ".config/gcloud",
        )
        for relative in credential_dirs:
            candidate = home / relative
            try:
                if candidate.is_dir():
                    target = candidate.resolve()
                    args.extend(["--tmpfs", str(target)])
            except OSError:
                # Do not silently treat a path we could not inspect as masked.
                raise RuntimeError(
                    f"unable to inspect credential directory for sandbox masking: {candidate}"
                )
        args.extend([
            "--chdir", str(cwd),
            "/bin/bash", "-lc", command,
        ])
        return args, True
    if cap.mode == "firejail":
        return [
            cap.executable or "firejail",
            "--quiet",
            "--private=" + str(cwd),
            "--net=none",
            "bash", "-lc", command,
        ], True
    if cap.mode == "sandbox-exec":
        profile = '(version 1)\n(allow default)\n(deny network*)\n'
        with_subdirs = str(cwd).replace('"', '\\"')
        profile += f'(deny file-write* (subpath "/"))\n(allow file-write* (subpath "{with_subdirs}"))\n'
        return ["sandbox-exec", "-p", profile, "bash", "-lc", command], True
    return command, False
