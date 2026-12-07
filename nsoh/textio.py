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
from dataclasses import dataclass
from pathlib import Path

__all__ = ["decode_exact", "encode_exact", "write_patch", "read_patch", "TextFile", "decode_bytes", "decode_line", "read_file", "read_text", "write_text", "write_file", "scrub",
           "detect_newline", "setup_stdio", "child_env", "SafeOut", "safe_print", "can_encode", "ASCII_FALLBACK",
           "normalize_newlines", "sanitize_terminal_text", "json_dumps", "read_json", "write_json", "append_text"]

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


_TRUSTED = ("cp125", "iso8859", "cp932", "shift_jis", "euc_jp", "euc_kr", "cp949", "gb", "big5", "koi8", "mac_", "cp874", "cp936", "cp950")


def _detector(data: bytes) -> str | None:
    """Optional help from charset-normalizer / chardet when the user has them installed (never required).
    Only well-known encodings are accepted (their guesses on tiny samples are noisy), never UTF-16/32 (handled by
    BOM/NUL heuristics) and never for very short input."""
    if len(data) < 40:
        return None
    guess = None
    try:
        from charset_normalizer import from_bytes          # type: ignore
        best = from_bytes(data[:200_000]).best()
        guess = _norm(best.encoding) if best else None
    except Exception:
        try:
            import chardet                                   # type: ignore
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
    except (UnicodeDecodeError, LookupError):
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
            if m and _norm(m.group(1).decode("ascii", "ignore")):
                cands.append(_norm(m.group(1).decode("ascii", "ignore")))
    if hint:
        cands.append(_norm(hint))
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


def sanitize_terminal_text(value, *, escape_controls: bool = False, preserve_sgr: bool = False) -> str:
    """Remove terminal control sequences from untrusted text before display.

    Newlines and tabs remain layout whitespace by default. Permission prompts can
    set escape_controls=True so even line breaks and control bytes are displayed
    visibly instead of being interpreted by the terminal. When preserve_sgr=True,
    only standard ANSI SGR colour/style sequences are retained for harness output.
    """
    text = scrub(str(value))
    out: list[str] = []
    i = 0
    size = len(text)
    while i < size:
        char = text[i]
        code = ord(char)
        if char == "\x1b":
            # CSI: ESC [ parameters/intermediates final-byte
            if i + 1 < size and text[i + 1] == "[":
                j = i + 2
                while j < size and 0x20 <= ord(text[j]) <= 0x3F:
                    j += 1
                if j < size and 0x40 <= ord(text[j]) <= 0x7E:
                    end = j + 1
                    seq = text[i:end]
                    if preserve_sgr and text[j] == "m":
                        out.append(seq)
                    elif escape_controls:
                        out.extend(f"\\x{ord(ch):02x}" if ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F else ch
                                   for ch in seq)
                    i = end
                    continue
            # OSC strings end at BEL or ST; DCS/PM/APC/SOS use ST.
            if i + 1 < size and text[i + 1] in ("]", "P", "^", "_", "X"):
                terminators = ("\x07", "\x1b\\") if text[i + 1] == "]" else ("\x1b\\",)
                j = i + 2
                while j < size:
                    if text.startswith(terminators[0], j) or (len(terminators) > 1 and text.startswith(terminators[1], j)):
                        j += len(terminators[0]) if text.startswith(terminators[0], j) else len(terminators[1])
                        break
                    j += 1
                seq = text[i:j]
                if escape_controls:
                    out.extend(f"\\x{ord(ch):02x}" if ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F else ch
                               for ch in seq)
                i = j
                continue
            # Two-byte ESC functions and malformed/incomplete escape sequences.
            if escape_controls:
                out.append("\\x1b")
                if i + 1 < size:
                    out.append(text[i + 1])
                    i += 2
                else:
                    i += 1
            else:
                i += 2 if i + 1 < size else 1
            continue
        # 8-bit C1 CSI, OSC, DCS, SOS, PM and APC controls.
        if code == 0x9B:
            j = i + 1
            while j < size and 0x20 <= ord(text[j]) <= 0x3F:
                j += 1
            if j < size and 0x40 <= ord(text[j]) <= 0x7E:
                seq = text[i:j + 1]
                if escape_controls:
                    out.extend(f"\\x{ord(ch):02x}" if 0x80 <= ord(ch) <= 0x9F else ch for ch in seq)
                i = j + 1
                continue
        if code in (0x90, 0x98, 0x9D, 0x9E, 0x9F):
            terminators = (0x07, 0x9C) if code == 0x9D else (0x9C,)
            j = i + 1
            while j < size and ord(text[j]) not in terminators:
                j += 1
            if j < size:
                j += 1
            seq = text[i:j]
            if escape_controls:
                out.extend(f"\\x{ord(ch):02x}" if 0x80 <= ord(ch) <= 0x9F else ch for ch in seq)
            i = j
            continue
        if ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F:
            if escape_controls:
                escapes = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
                out.append(escapes.get(char, f"\\x{ord(char):02x}"))
            elif char in ("\n", "\t"):
                out.append(char)
            i += 1
            continue
        out.append(char)
        i += 1
    return "".join(out)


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
def detect_newline(raw: str) -> str:
    crlf, lf, cr = raw.count("\r\n"), raw.count("\n") - raw.count("\r\n"), raw.count("\r") - raw.count("\r\n")
    if crlf == lf == cr == 0:
        return "\n"
    top = max((crlf, "\r\n"), (lf, "\n"), (cr, "\r"))
    return top[1]


def normalize_newlines(raw: str) -> str:
    return raw.replace("\r\n", "\n").replace("\r", "\n") if "\r" in raw else raw


@dataclass
class TextFile:
    """A decoded file plus what is needed to write it back byte-compatibly."""
    text: str                       # always '\n' newlines in memory
    encoding: str = "utf-8"
    bom: bool = False
    newline: str = "\n"
    existed: bool = True

    def encode(self, text: str | None = None) -> tuple[bytes, str, bool]:
        """-> (bytes, encoding_used, upgraded). Upgrades to UTF-8 only when the old encoding cannot hold the text."""
        body = scrub(self.text if text is None else text)
        if self.newline != "\n":
            body = body.replace("\n", self.newline)
        enc, upgraded = self.encoding, False
        if not can_encode(body, enc):
            enc, upgraded = "utf-8", True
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
    return TextFile(normalize_newlines(scrub(text)), enc, bom, detect_newline(text), True)


def read_text(path, default: str | None = None) -> str:
    """Drop-in for Path.read_text(): any encoding, '\\n' newlines, never raises on decoding."""
    tf = read_file(path)
    if not tf.existed and default is not None:
        return default
    return tf.text


def write_file(path, tf: TextFile, text: str | None = None) -> tuple[str, bool]:
    """Atomically write using tf's encoding/BOM/newlines; return (encoding_used, upgraded_to_utf8)."""
    p = Path(path)
    data, enc, up = tf.encode(text)
    p.parent.mkdir(parents=True, exist_ok=True)
    mode = None
    try:
        if p.exists() and not p.is_symlink():
            mode = stat.S_IMODE(p.stat().st_mode)
    except OSError:
        mode = None
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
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
    """Atomic UTF-8 JSON write (state files are always UTF-8 so they survive moving between machines)."""
    p = Path(path)
    tmp = p.with_name(p.name + ".tmp")
    write_text(tmp, json_dumps(obj, **kw))
    os.replace(tmp, p)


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
        s = sanitize_terminal_text(s, preserve_sgr=True) if isinstance(s, str) else s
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
    """Build a child environment without forwarding credential-bearing variables."""
    combined = {**os.environ, **(extra or {})}
    blocked = ("key", "token", "secret", "password")
    clean = {
        name: value for name, value in combined.items()
        if not any(part in str(name).casefold() for part in blocked)
    }
    clean["PYTHONUTF8"] = "1"
    clean["PYTHONIOENCODING"] = "utf-8"
    return clean
