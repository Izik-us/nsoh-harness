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


def _run_bytes(cmd, cwd, timeout: int, env: dict | None) -> tuple[int, bytes, bytes, str]:
    """-> (returncode, stdout bytes, stderr bytes, error text). error text is set only for timeout / not found."""
    try:
        p = subprocess.run(
            cmd, cwd=str(cwd), env=child_env(env),
            capture_output=True, timeout=timeout,
            shell=isinstance(cmd, str), stdin=subprocess.DEVNULL,
        )
        return p.returncode, (p.stdout or b""), (p.stderr or b""), ""
    except subprocess.TimeoutExpired:
        return 124, b"", b"", f"TIMEOUT after {timeout}s"
    except (FileNotFoundError, OSError) as e:
        return 127, b"", b"", str(e)


def run(cmd, cwd, timeout: int = 300, env: dict | None = None, exact: bool = False) -> tuple[int, str]:
    """Run a subprocess; returns (returncode, output). 124 = timeout, 127 = not found.
    Output is captured as BYTES and decoded with the universal fallback chain (never UnicodeDecodeError).
    Normally the output is stdout followed by stderr. With exact=True it is ONLY stdout, decoded losslessly
    (surrogateescape) so patches can be fed back to git byte-for-byte without a stray warning inside them;
    use run_split when the error stream is needed too."""
    rc, out, err, failure = _run_bytes(cmd, cwd, timeout, env)
    if failure:
        return rc, failure
    if exact:
        return rc, decode_exact(out)
    return rc, decode_bytes(out + err)[0]


def run_split(cmd, cwd, timeout: int = 300, env: dict | None = None) -> tuple[int, str, str]:
    """Like run(exact=True) but also returns stderr separately: (returncode, exact stdout, stderr)."""
    rc, out, err, failure = _run_bytes(cmd, cwd, timeout, env)
    if failure:
        return rc, "", failure
    return rc, decode_exact(out), decode_bytes(err)[0]


def rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()
