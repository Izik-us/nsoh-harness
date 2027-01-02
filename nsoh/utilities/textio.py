"""Universal text I/O for NSOH: every read, write, print and subprocess goes through here.

Why this exists (v0.4): on Windows the default text encoding is the ANSI code page (cp1252), so any bare
`Path.write_text(...)` / `open(...)` / `print(...)` / `subprocess(text=True)` dies with
`UnicodeEncodeError: 'charmap' codec can't encode character '\\u2248'` the moment a repo contains a character outside
that code page. One hard-coded encoding is the wrong fix because real repositories mix encodings (UTF-8, UTF-8 with
BOM, UTF-16, cp1252, latin-1, Shift-JIS ...). So instead:

* READ  : sniff the encoding per file (BOM -> PEP 263 cookie -> strict UTF-8 -> UTF-16 heuristic -> explicit
          fallbacks -> locale ANSI code page -> optional charset-normalizer/chardet -> OEM code page -> cp1252 ->
          latin-1, which can never fail).
* WRITE : write a file back in the encoding it was read in (BOM and CRLF/LF/CR style preserved). Only if new text
          cannot be represented in that encoding is the file upgraded to UTF-8 (reported, never silent).
          New files are UTF-8 (no BOM).
* STDIO : never crash on output. Streams get errors="replace" and, when redirected, UTF-8; glyphs a legacy console
          cannot show are transliterated to ASCII.
* CHILD : subprocesses are asked for UTF-8 (PYTHONUTF8/PYTHONIOENCODING) and their bytes are decoded with the same
          fallback chain, so garbage bytes become U+FFFD instead of exceptions.

Pure stdlib. Everything here is total: no function in this module raises on bad bytes or unencodable characters.
"""
from __future__ import annotations

import codecs
import locale
import os
import re
import stat
import sys
import tempfile
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path

# Windows can transiently reject concurrent ReplaceFile/MoveFile operations on the same target.
# Keep one short-lived in-process lock per normalized destination; weak values avoid an unbounded
# registry as NSOH writes state files across many workspaces.
_REPLACE_LOCKS: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
_REPLACE_LOCKS_GUARD = threading.Lock()


def _path_replace_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _REPLACE_LOCKS_GUARD:
        lock = _REPLACE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPLACE_LOCKS[key] = lock
        return lock



__all__ = ["decode_exact", "encode_exact", "write_patch", "read_patch", "TextFile", "decode_bytes", "decode_line", "read_file", "read_text", "write_text", "write_file", "scrub",
           "detect_newline", "setup_stdio", "child_env", "SafeOut", "safe_print", "can_encode", "ASCII_FALLBACK",
           "normalize_newlines", "line_endings", "write_bytes_atomic", "json_dumps", "read_json", "write_json", "append_text"]

# (BOM bytes, codec that consumes the BOM, explicit codec we record so the byte order survives a write-back)
_BOMS = ((codecs.BOM_UTF32_LE, "utf-32", "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32", "utf-32-be"),
         (codecs.BOM_UTF8, "utf-8-sig", "utf-8"), (codecs.BOM_UTF16_LE, "utf-16", "utf-16-le"),
         (codecs.BOM_UTF16_BE, "utf-16", "utf-16-be"))
_BOM_FOR = {"utf-8": codecs.BOM_UTF8, "utf-16-le": codecs.BOM_UTF16_LE, "utf-16-be": codecs.BOM_UTF16_BE,
            "utf-32-le": codecs.BOM_UTF32_LE, "utf-32-be": codecs.BOM_UTF32_BE}
_COOKIE = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")
_SURROGATE = re.compile("[\ud800-\udfff]")


# --------------------------------------------------------------------------------------------- codec helpers
def _norm(name: str | None) -> str | None:
    try:
        return codecs.lookup(name).name if name else None
    except LookupError:
        return None


def _ansi_codepage() -> str | None:
    try:
        if os.name == "nt":
            import ctypes
            return _norm(f"cp{ctypes.windll.kernel32.GetACP()}")
        return _norm(locale.getpreferredencoding(False))
    except Exception:
        try:
            return _norm(locale.getpreferredencoding(False))
        except Exception:
            return None


def _oem_codepage() -> str | None:
    """Windows console (cmd.exe built-ins, many CLI tools) speak the OEM code page, e.g. cp437/cp850."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        return _norm(f"cp{ctypes.windll.kernel32.GetOEMCP()}")
    except Exception:
        return None


_TRUSTED = ("cp125", "iso8859", "cp932", "shift_jis", "euc_jp", "euc_kr", "cp949", "gb", "big5", "koi8", "mac-", "cp874", "cp936", "cp950")
# Codecs that are registered as text encodings but either always fail ("undefined") or reinterpret backslashes and
# ASCII text instead of mapping bytes to characters; a declaration naming one is treated as absent.
_NON_TEXT_CODECS = {"undefined", "unicode-escape", "raw-unicode-escape", "idna", "punycode"}


def _text_codec(name: str | None) -> str | None:
    """Normalised codec name if `name` is a real text encoding, else None."""
    try:
        info = codecs.lookup(name) if name else None
    except (LookupError, TypeError, ValueError):
        return None
    if info is None or not getattr(info, "_is_text_encoding", True) or info.name in _NON_TEXT_CODECS:
        return None
    return info.name


def _detector(data: bytes) -> str | None:
    """Optional help from charset-normalizer / chardet when the user has them installed (never required).
    Only well-known encodings are accepted (their guesses on tiny samples are noisy), never UTF-16/32 (handled by
    BOM/NUL heuristics) and never for very short input."""
    if len(data) < 40:
        return None
    guess = None
    try:
        from charset_normalizer import from_bytes  # type: ignore
        best = from_bytes(data[:200_000]).best()
        guess = _norm(best.encoding) if best else None
    except Exception:
        try:
            import chardet  # type: ignore
            d = chardet.detect(data[:200_000])
            guess = _norm(d.get("encoding")) if d and (d.get("confidence") or 0) >= 0.7 else None
        except Exception:
            guess = None
    return guess if guess and guess.startswith(_TRUSTED) else None


def _looks_utf16(data: bytes) -> str | None:
    """BOM-less UTF-16: Windows tools (PowerShell `>`, some editors) write it. Alternating NULs give it away."""
    sample = data[:4000]
    if len(sample) < 4 or b"\x00" not in sample:
        return None
    even, odd = sample[0::2].count(0), sample[1::2].count(0)
    half = len(sample) / 2
    if odd > 0.4 * half and even < 0.05 * half:
        return "utf-16-le"
    if even > 0.4 * half and odd < 0.05 * half:
        return "utf-16-be"
    return None


def _strict(data: bytes, enc: str) -> str | None:
    try:
        return data.decode(enc)
    except (UnicodeError, LookupError, ValueError):
        return None


def decode_bytes(data: bytes, hint: str | None = None, path_hint: str = "", fallbacks: tuple = ()) -> tuple[str, str, bool]:
    """bytes -> (text, encoding, bom). Total: never raises. The returned encoding round-trips the text."""
    if not data:
        return "", "utf-8", False
    for bom, codec, name in _BOMS:                           # utf-32 LE BOM starts with the utf-16 LE BOM: longest first
        if data.startswith(bom):
            t = _strict(data, codec)
            if t is not None:
                return t, name, True
    cands: list[str] = []
    if path_hint.endswith((".py", ".pyw")):                  # PEP 263 coding cookie in the first two lines
        for line in data.split(b"\n", 2)[:2]:
            m = _COOKIE.match(line)
            if m and _text_codec(m.group(1).decode("ascii", "ignore")):
                cands.append(_text_codec(m.group(1).decode("ascii", "ignore")))
    if hint:
        cands.append(_text_codec(hint))
    u16 = _looks_utf16(data)                                 # BEFORE utf-8: NUL bytes are valid UTF-8, so utf-16 would hide
    if u16:
        cands.append(u16)
    cands.append("utf-8")
    t = None
    for enc in [c for c in cands if c]:
        t = _strict(data, enc)
        if t is not None:
            return t, enc, False
    guess = _detector(data)
    for enc in [*fallbacks, _ansi_codepage(), guess, _oem_codepage(), "cp1252"]:
        if enc and enc not in ("ascii",):
            t = _strict(data, enc)
            if t is not None:
                return t, enc, False
    return data.decode("latin-1"), "latin-1", False          # every byte maps: cannot fail


def decode_line(b: bytes) -> str:
    """One line of subprocess output. Prefer UTF-8, else the console/ANSI/OEM pages, else replace."""
    t = _strict(b, "utf-8")
    if t is not None:
        return t
    # Match decode_bytes(): prefer the Windows ANSI code page for ambiguous
    # single-byte output, then try the OEM console page used by cmd.exe tools.
    # Bytes alone cannot distinguish cp1252 from cp437 (for example, 0xE9),
    # so keep the order consistent with the file-decoding fallback policy.
    for enc in (_ansi_codepage(), _oem_codepage(), "cp1252"):
        if enc:
            t = _strict(b, enc)
            if t is not None:
                return t
    return b.decode("utf-8", "replace")


def decode_exact(b: bytes) -> str:
    """bytes -> str that encodes back to the SAME bytes (UTF-8 + surrogateescape). For patches/diffs only."""
    return b.decode("utf-8", "surrogateescape")


def encode_exact(s: str) -> bytes:
    return s.encode("utf-8", "surrogateescape")


def scrub(s: str) -> str:
    """Remove what no encoder or SQLite will accept: lone surrogates (from surrogateescape/bad slices)."""
    return _SURROGATE.sub("\ufffd", s) if s and _SURROGATE.search(s) else s


def can_encode(s: str, encoding: str | None) -> bool:
    try:
        s.encode(encoding or "utf-8")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


# --------------------------------------------------------------------------------------------- newline handling
_TERMINATOR = re.compile(r"\r\n|\r|\n")
_COOKIE_TEXT = re.compile(r"^([ \t\f]*#.*?coding[:=][ \t]*)([-\w.]+)")


def detect_newline(raw: str) -> str:
    crlf, lf, cr = raw.count("\r\n"), raw.count("\n") - raw.count("\r\n"), raw.count("\r") - raw.count("\r\n")
    if crlf == lf == cr == 0:
        return "\n"
    top = max((crlf, "\r\n"), (lf, "\n"), (cr, "\r"))
    return top[1]


def normalize_newlines(raw: str) -> str:
    return raw.replace("\r\n", "\n").replace("\r", "\n") if "\r" in raw else raw


def line_endings(raw: str) -> tuple[str, ...] | None:
    """Terminator of every line of `raw`, in order, when the file mixes styles; None when it uses one style."""
    if "\r" not in raw:
        return None
    ends = tuple(m.group() for m in _TERMINATOR.finditer(raw))
    return ends if len(set(ends)) > 1 else None


def _restore_endings(old: str, new: str, ends: tuple[str, ...], default: str) -> str:
    """Re-attach terminators to `new` ('\\n' text): lines that correspond to a line of `old` keep that line's own
    terminator; new lines get `default` (the file's majority style)."""
    old_lines, new_lines = old.split("\n"), new.split("\n")
    mapping: list[int | None] = [None] * len(new_lines)
    head = 0
    limit = min(len(old_lines), len(new_lines))
    while head < limit and old_lines[head] == new_lines[head]:
        mapping[head] = head
        head += 1
    tail = 0
    while (tail < limit - head and old_lines[len(old_lines) - 1 - tail] == new_lines[len(new_lines) - 1 - tail]):
        mapping[len(new_lines) - 1 - tail] = len(old_lines) - 1 - tail
        tail += 1
    if head < len(old_lines) - tail or head < len(new_lines) - tail:
        import difflib
        a, b = old_lines[head:len(old_lines) - tail], new_lines[head:len(new_lines) - tail]
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if op in ("equal", "replace"):
                for k in range(min(i2 - i1, j2 - j1)):
                    mapping[head + j1 + k] = head + i1 + k
    out = []
    for j, line in enumerate(new_lines):
        out.append(line)
        if j < len(new_lines) - 1:
            i = mapping[j]
            out.append(ends[i] if i is not None and i < len(ends) else default)
    return "".join(out)


def _fix_declaration(body: str, enc: str) -> str:
    """Rewrite a PEP 263 / Emacs coding declaration in the first two lines so it names `enc`."""
    lines = body.split("\n", 2)
    for k in range(min(2, len(lines))):
        m = _COOKIE_TEXT.match(lines[k])
        if m:
            if _norm(m.group(2)) != _norm(enc):
                lines[k] = m.group(1) + enc + lines[k][m.end(2):]
            break
    return "\n".join(lines)


@dataclass
class TextFile:
    """A decoded file plus what is needed to write it back byte-compatibly."""
    text: str                       # always '\n' newlines in memory
    encoding: str = "utf-8"
    bom: bool = False
    newline: str = "\n"             # majority style; used for every line of a uniform file and for new lines
    existed: bool = True
    endings: tuple[str, ...] | None = None   # per-line terminators of a mixed-style file (None: uniform)

    @classmethod
    def from_decoded(cls, decoded: str, encoding: str, bom: bool) -> "TextFile":
        return cls(normalize_newlines(scrub(decoded)), encoding, bom, detect_newline(decoded), True,
                   line_endings(decoded))

    def encode(self, text: str | None = None) -> tuple[bytes, str, bool]:
        """-> (bytes, encoding_used, upgraded). Upgrades to UTF-8 only when the old encoding cannot hold the text."""
        body = scrub(self.text if text is None else text)
        if self.endings:
            body = _restore_endings(scrub(self.text), body, self.endings, self.newline)
        elif self.newline != "\n":
            body = body.replace("\n", self.newline)
        enc, upgraded = self.encoding, False
        if not can_encode(body, enc):
            enc, upgraded = "utf-8", True
            body = _fix_declaration(body, enc)
        data = body.encode(enc, "replace")
        if self.bom and not upgraded and enc in _BOM_FOR:
            data = _BOM_FOR[enc] + data
        return data, enc, upgraded


# --------------------------------------------------------------------------------------------- file API
def read_file(path, hint: str | None = None) -> TextFile:
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError:
        return TextFile("", existed=False)
    text, enc, bom = decode_bytes(data, hint, p.name)
    return TextFile.from_decoded(text, enc, bom)


def read_text(path, default: str | None = None) -> str:
    """Drop-in for Path.read_text(): any encoding, '\\n' newlines, never raises on decoding."""
    tf = read_file(path)
    if not tf.existed and default is not None:
        return default
    return tf.text


def _default_file_mode() -> int:
    """Mode a plain open() would give a new file: 0o666 minus the process umask."""
    mask = os.umask(0o022)
    os.umask(mask)
    return 0o666 & ~mask


def write_bytes_atomic(path, data: bytes, mode: int | None = None) -> None:
    """Atomically replace `path` with `data`. A symlink is followed (its target is written, the link stays); an
    existing file keeps its mode, a new file gets the normal umask-derived mode unless `mode` is given."""
    p = Path(path)
    if p.is_symlink():
        p = Path(os.path.realpath(p))
    p.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = stat.S_IMODE(p.stat().st_mode) if p.exists() else _default_file_mode()
        except OSError:
            mode = _default_file_mode()
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        # Serialize replacement of one destination within this process. Unique temporary
        # files prevent temp-name collisions, but Windows can still return ERROR_ACCESS_DENIED
        # when multiple threads concurrently replace the same destination.
        with _path_replace_lock(p):
            if os.name == "nt":
                import time
                deadline = time.monotonic() + 1
                while True:
                    try:
                        os.replace(tmp, p)
                        break
                    except PermissionError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.005)
            else:
                os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_file(path, tf: TextFile, text: str | None = None) -> tuple[str, bool]:
    """Atomically write using tf's encoding/BOM/newlines; return (encoding_used, upgraded_to_utf8)."""
    data, enc, up = tf.encode(text)
    write_bytes_atomic(path, data)
    return enc, up


def write_text(path, text: str, like: TextFile | None = None) -> tuple[str, bool]:
    """Drop-in for Path.write_text(). New files: UTF-8, '\\n'. With `like`: the original file's encoding/BOM/newlines."""
    return write_file(path, like or TextFile("", "utf-8", False, "\n", False), text)


def write_patch(path, patch: str) -> None:
    """Patches are written byte-exact (files in other encodings keep their bytes inside the diff)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(encode_exact(patch if patch.endswith("\n") else patch + "\n"))


def read_patch(path) -> str:
    try:
        return decode_exact(Path(path).read_bytes())
    except OSError:
        return ""


def append_text(path, text: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "ab") as f:
        f.write(scrub(text).encode("utf-8", "replace"))


# --------------------------------------------------------------------------------------------- json (state files)
def json_dumps(obj, **kw) -> str:
    import json
    kw.setdefault("ensure_ascii", False)
    kw.setdefault("default", str)
    return scrub(json.dumps(obj, **kw))


def read_json(path, default=None):
    import json
    try:
        return json.loads(read_text(path))
    except (ValueError, OSError):
        return default


def write_json(path, obj, **kw) -> None:
    """Atomic UTF-8 JSON write (state files are always UTF-8 so they survive moving between machines). The temporary
    file has a unique name in the same directory, so concurrent writers never collide; the last complete write wins."""
    write_text(Path(path), json_dumps(obj, **kw))


class file_lock:
    """Exclusive advisory lock on `<path>.lock` for a read-modify-write of a shared state file (between processes and
    between threads). POSIX: flock; Windows: msvcrt byte lock. Usage: `with file_lock(path): ...`."""

    def __init__(self, path, timeout: float = 30.0):
        self.lock_path, self.timeout, self.f = Path(str(path) + ".lock"), timeout, None

    def __enter__(self):
        import time
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.lock_path, "a+b")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    self.f.seek(0)
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                assert self.f is not None
                return self
            except OSError:
                if time.monotonic() > deadline:       # never deadlock on a stuck holder: proceed unlocked
                    return self
                time.sleep(0.01)

    def __exit__(self, *exc):
        assert self.f is not None
        try:
            if os.name == "nt":
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self.f.close()
        return False


# --------------------------------------------------------------------------------------------- terminal output
ASCII_FALLBACK = {
    "─": "-", "━": "=", "│": "|", "┃": "|", "┌": "+", "┐": "+", "└": "+", "┘": "+", "├": "+", "┤": "+", "╭": "+", "╮": "+",
    "╰": "+", "╯": "+", "█": "#", "▓": "#", "▒": "+", "░": ".", "▄": "m", "▀": "m", "▌": "|", "▐": "|", "●": "*", "○": "o",
    "◇": "<>", "◆": "<>", "✓": "v", "✔": "v", "✗": "x", "✕": "x", "✦": "*", "❯": ">", "⚡": "!", "⏱": "t", "⎿": "`", "…": "...",
    "→": "->", "←": "<-", "⊕": "+", "＋": "+", "•": "*", "·": ".", "≈": "~=", "≤": "<=", "≥": ">=", "≠": "!=", "×": "x",
    "—": "-", "–": "-", "‘": "'", "’": "'", "“": '"', "”": '"', "■": "#", "▶": ">", "◀": "<", "★": "*", "☆": "*",
}
_ASCII_TABLE = {ord(k): v for k, v in ASCII_FALLBACK.items()}


def _enc_of(stream) -> str:
    return _norm(getattr(stream, "encoding", None)) or "utf-8"


class SafeOut:
    """Wraps any text stream so that write() can never raise UnicodeEncodeError (nor a lone-surrogate error)."""

    def __init__(self, raw):
        self.raw = raw

    def write(self, s):
        s = scrub(s) if isinstance(s, str) else s
        try:
            return self.raw.write(s)
        except UnicodeEncodeError:
            enc = _enc_of(self.raw)
            t = s.translate(_ASCII_TABLE)
            return self.raw.write(t.encode(enc, "replace").decode(enc, "replace"))

    def __getattr__(self, name):                            # isatty, flush, encoding, fileno, buffer ...
        return getattr(self.raw, name)


def safe_print(*a, sep=" ", end="\n", file=None, flush=False):
    out = file or sys.stdout
    SafeOut(out).write(sep.join(str(x) for x in a) + end)
    if flush and hasattr(out, "flush"):
        out.flush()


def setup_stdio() -> None:
    """Call once at program start. Streams never raise on encode/decode; redirected streams become UTF-8."""
    for name in ("stdout", "stderr", "stdin"):
        s = getattr(sys, name, None)
        if s is None or not hasattr(s, "reconfigure"):
            continue
        try:
            tty = s.isatty()
        except Exception:
            tty = False
        enc = _enc_of(s)
        try:
            if name == "stdin":
                s.reconfigure(encoding=("utf-8" if not tty else enc), errors="replace")
            else:
                s.reconfigure(encoding=("utf-8" if (not tty and enc != "utf-8") else enc), errors="replace")
        except Exception:
            pass
    os.environ.setdefault("PYTHONUTF8", "1")                  # children (pytest, python -c ...) inherit UTF-8 mode
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")


def child_env(extra: dict | None = None) -> dict:
    """Environment for subprocesses: UTF-8 output, no pagers, credentials, or inherited Git config overrides."""
    env = {
        k: v for k, v in os.environ.items()
        if not _SECRET_ENV.search(k) and not k.upper().startswith("GIT_CONFIG_")
    }
    return {**env, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", **(extra or {})}


_SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD", re.IGNORECASE)


class JSONFileError(ValueError):
    """A settings/state file exists but cannot be used (does not parse, or has the wrong shape)."""


def read_json_strict(path):
    """Parse a JSON file that must be valid: errors name the file and the parse position instead of returning a
    default (a missing file is the caller's business: check existence first)."""
    import json
    try:
        text = read_text(path)
    except OSError as e:
        raise JSONFileError(f"{path}: cannot be read: {e}") from e
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise JSONFileError(f"{path}: invalid JSON at line {e.lineno} column {e.colno}: {e.msg}") from e
