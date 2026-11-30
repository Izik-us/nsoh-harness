from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

from .textio import child_env, decode_bytes, decode_exact


def sha1(data) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    return hashlib.sha1(data).hexdigest()


def est_tokens(text: str) -> int:
    """Cheap token estimate (code averages ~3.4 chars/token for Gemma-class tokenizers)."""
    return max(1, int(len(text) / 3.4))


_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def split_ident(name: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"[^A-Za-z0-9]+", name):
        out += [m.group(0).lower() for m in _CAMEL.finditer(part)]
    return out


def clip(text: str, limit: int, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    extra = len(text) - limit
    if tail:
        return f"[+{extra} chars]…" + text[-limit:]
    return text[:limit] + f"…[+{extra} chars]"


def clip_mid(text: str, limit: int, head: float = 0.35) -> str:
    """Keep the start AND the end (errors/summaries live at the end of command output)."""
    if len(text) <= limit:
        return text
    h = int(limit * head)
    t = limit - h
    return f"{text[:h]}\n…[{len(text) - limit} chars omitted from the model's view]…\n{text[-t:]}"


def run(cmd, cwd, timeout: int = 300, env: dict | None = None, exact: bool = False) -> tuple[int, str]:
    """Run a subprocess; returns (returncode, combined output). 124 = timeout, 127 = not found.
    Output is captured as BYTES and decoded with the universal fallback chain (never UnicodeDecodeError). With
    exact=True it is decoded losslessly (surrogateescape) so patches can be fed back to git byte-for-byte."""
    try:
        p = subprocess.run(
            cmd, cwd=str(cwd), env=child_env(env),
            capture_output=True, timeout=timeout,
            shell=isinstance(cmd, str), stdin=subprocess.DEVNULL,
        )
        raw = (p.stdout or b"") + (p.stderr or b"")
        return p.returncode, (decode_exact(raw) if exact else decode_bytes(raw)[0])
    except subprocess.TimeoutExpired:
        return 124, f"TIMEOUT after {timeout}s"
    except (FileNotFoundError, OSError) as e:
        return 127, str(e)


def rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()
