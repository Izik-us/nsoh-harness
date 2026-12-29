"""Search/replace edit protocol with whitespace-tolerant matching and precise failure hints."""
from __future__ import annotations

import difflib
from dataclasses import dataclass
from pathlib import Path

from ..index.symbols import index_source
from ..utilities.textio import (
    TextFile,
    decode_bytes,
    normalize_newlines,
    write_bytes_atomic,
    write_file,
)


class EditError(Exception):
    pass


@dataclass
class Edit:
    file: str
    search: str
    replace: str
    expected: str | None = None
    replace_file: bool = False
    require_absent: bool = False


def parse_edits(data) -> list[Edit]:
    out = []
    for e in (data or {}).get("edits", []):
        path = str(e["file"]).strip().replace("\\", "/")
        out.append(Edit(path[2:] if path.startswith("./") else path, str(e["search"]), str(e["replace"])))
    return out


_TAB = 4                                    # tab width used only to compare and convert relative indentation


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _width(line: str) -> int:
    return len(line[:_indent(line)].expandtabs(_TAB))


def _shape(lines: list[str]) -> list[tuple[int | None, str]]:
    """(indent relative to the first line, stripped text) per line; blank lines match any indentation."""
    base = _width(lines[0]) if lines else 0
    return [((_width(x) - base) if x.strip() else None, x.strip()) for x in lines]


def _flat(lines: list[str]) -> bool:
    return all(rel in (None, 0) for rel, _ in _shape(lines))


def _fuzzy(lines: list[str], s_lines: list[str], r_lines: list[str] | None = None) -> list[int]:
    """Windows whose text matches ignoring indentation, AND whose block shape (indentation relative to the first
    line) agrees, so a match cannot move a line in or out of a block. A completely flat search (the model dropped
    all indentation) carries no shape; it is accepted only when the replacement states its own block structure."""
    n = len(s_lines)
    key = [x.strip() for x in s_lines]
    shape = _shape(s_lines)
    loose = _flat(s_lines) and r_lines is not None and not _flat(r_lines)
    return [i for i in range(len(lines) - n + 1)
            if [x.strip() for x in lines[i:i + n]] == key and (loose or _shape(lines[i:i + n]) == shape)]


def _uses_tabs(window: list[str], lines: list[str]) -> bool:
    for group in (window, lines):
        tabs = sum(1 for x in group if x[:1] == "\t")
        spaces = sum(1 for x in group if x[:1] == " ")
        if tabs or spaces:
            return tabs > spaces
    return False


def _reindent(lines: list[str], at: int, s_lines: list[str], r_lines: list[str]) -> list[str]:
    """Move the replacement onto the matched block: same relative shape, written with the file's own indent chars."""
    base_ws = lines[at][:_indent(lines[at])]
    base_w, s_base = _width(lines[at]), _width(s_lines[0])
    tabs = _uses_tabs(lines[at:at + len(s_lines)], lines)
    out = []
    for line in r_lines:
        if not line.strip():
            out.append("")
            continue
        rel = _width(line) - s_base
        body = line.lstrip(" \t")
        if rel == 0:
            out.append(base_ws + body)
            continue
        target = max(0, base_w + rel)
        if tabs:
            ws = "\t" * (target // _TAB) + " " * (target % _TAB)
        elif rel > 0 and "\t" not in base_ws:
            ws = base_ws + " " * rel
        else:
            ws = " " * target
        out.append(ws + body)
    return out


_HINT_MAX_LINES = 50_000
_HINT_MAX_WINDOWS = 200


def _closest(lines: list[str], s_lines: list[str]) -> str:
    n = len(s_lines)
    stripped = [x.strip() for x in lines]
    target = "\n".join(x.strip() for x in s_lines)
    wanted: dict[str, list[int]] = {}
    for k, x in enumerate(s_lines):
        if x.strip():
            wanted.setdefault(x.strip(), []).append(k)
    # Cheap pre-filter: only windows that share at least one exact (stripped) line with the search, best first.
    votes: dict[int, int] = {}
    for pos, x in enumerate(stripped):
        for k in wanted.get(x, ()):
            start = pos - k
            if 0 <= start <= max(0, len(lines) - n):
                votes[start] = votes.get(start, 0) + 1
    if votes:
        starts = sorted(votes, key=lambda i: (-votes[i], i))[:_HINT_MAX_WINDOWS]
    elif len(lines) <= _HINT_MAX_LINES and len(lines) * max(1, n) <= 2_000_000:
        starts = range(max(1, len(lines) - n + 1))
    else:
        return "no similar text found (file too large for a closest-match hint)"
    best, bi = -1.0, 0
    for i in starts:
        r = difflib.SequenceMatcher(None, target, "\n".join(stripped[i:i + n])).quick_ratio()
        if r > best or (r == best and i < bi):
            best, bi = r, i
    snippet = "\n".join(lines[bi:bi + min(n, 6)])
    return f"closest text is at lines {bi + 1}-{bi + n}:\n{snippet}"


def _safe_path(root: Path, rel: str) -> Path:
    p = (root / rel).resolve()
    if root.resolve() not in p.parents and p != root.resolve():
        raise EditError(f"path escapes repository: {rel}")
    if any(part.casefold().rstrip(". ") == ".git" for part in p.relative_to(root.resolve()).parts):
        raise EditError(f"refusing to edit inside a .git directory: {rel} (git metadata is never editable)")
    return p


def apply_edits(root: Path, edits: list[Edit], notes: list | None = None) -> list[str]:
    """Apply atomically (all or nothing). Returns changed relative paths. Raises EditError with a repair hint.
    Files keep their own encoding, BOM and newline style (CRLF files match the model's '\\n' search text); only if the
    new text cannot be encoded in the file's encoding is it upgraded to UTF-8, and that is reported in `notes`."""
    root = Path(root).resolve()
    work: dict[str, str | None] = {}
    meta: dict[str, TextFile] = {}
    originals: dict[str, bytes | None] = {}
    modes: dict[str, int] = {}
    paths: dict[str, Path] = {}
    for i, e in enumerate(edits, 1):
        rel = str(e.file).strip().replace("\\", "/")
        rel = rel[2:] if rel.startswith("./") else rel
        p = _safe_path(root, rel)
        if p == root or not p.name:
            raise EditError(f"edit {i}: expected a file path inside the repository")
        key = p.relative_to(root).as_posix()
        if key not in work:
            try:
                raw = p.read_bytes()
            except FileNotFoundError:
                raw = None
                tf = None
            except OSError as exc:
                raise EditError(f"edit {i}: cannot read {rel}: {exc}") from exc
            if raw is not None:
                decoded, encoding, bom = decode_bytes(raw, path_hint=p.name)
                tf = TextFile.from_decoded(decoded, encoding, bom)
                meta[key] = tf
                work[key] = tf.text
                try:
                    modes[key] = p.stat().st_mode & 0o7777
                except OSError:
                    pass
            else:
                tf = None
                work[key] = None
            originals[key], paths[key] = raw, p
        text = work[key]
        if text is not None:
            # The file is held with '\n' newlines; the write path restores its own terminators. Edit text carrying
            # CR/CRLF must be normalised the same way or it would add doubled or stray carriage returns.
            e = Edit(e.file, normalize_newlines(e.search), normalize_newlines(e.replace),
                     e.expected, e.replace_file, e.require_absent)
        if e.require_absent and originals[key] is not None:
            raise EditError(f"edit {i}: file {rel} already exists; refusing to overwrite a newly appeared file")
        if e.expected is not None and text != e.expected:
            raise EditError(f"edit {i}: file {rel} changed since it was read")
        if e.replace_file:
            if text is None:
                raise EditError(f"edit {i}: file {rel} does not exist for expected-content replacement")
            if e.expected is None:
                raise EditError(f"edit {i}: full-file replacement requires expected content")
            work[key] = e.replace
            continue
        if text is None:
            if e.search.strip():
                raise EditError(f"edit {i}: file {rel} does not exist; use an empty `search` to create a new file")
            work[key] = e.replace
            continue
        if not e.search and text == "" and e.expected == "":
            work[key] = e.replace
            continue
        if not e.search.strip():
            raise EditError(f"edit {i}: empty `search` for existing file {rel}; expected-content replacement is required")
        n = text.count(e.search)
        if n == 1:
            work[key] = text.replace(e.search, e.replace, 1)
            continue
        if n > 1:
            raise EditError(f"edit {i}: `search` matches {n} places in {rel}; include more surrounding lines to make it unique")
        lines, s_lines = text.split("\n"), e.search.strip("\n").split("\n")
        r_lines = e.replace.strip("\n").split("\n") if e.replace.strip("\n") else []
        hits = _fuzzy(lines, s_lines, r_lines)
        if len(hits) == 1:
            at = hits[0]
            lines[at:at + len(s_lines)] = _reindent(lines, at, s_lines, r_lines)
            work[key] = "\n".join(lines)
            if notes is not None:
                notes.append(f"{key}: edit {i} matched lines {at + 1}-{at + len(s_lines)} only after ignoring "
                             "indentation; the replacement was re-indented to that block - check the result")
            continue
        raise EditError(f"edit {i}: `search` not found in {rel} (copy it EXACTLY from the context). " + _closest(lines, s_lines))

    def unchanged(key: str) -> bool:
        p, original = paths[key], originals[key]
        try:
            current = p.read_bytes()
        except FileNotFoundError:
            current = None
        except OSError as exc:
            raise EditError(f"cannot recheck {key} before writing: {exc}") from exc
        if current != original:
            raise EditError(f"file {key} changed since it was read")
        return True

    for key in work:
        unchanged(key)

    written: list[str] = []
    try:
        for key, txt in work.items():
            unchanged(key)
            tf = meta.get(key) or TextFile("", "utf-8", False, "\n", False)
            written.append(key)                  # before the write: an interrupt mid-write must still roll it back
            _, upgraded = write_file(paths[key], tf, txt)
            if upgraded and notes is not None:
                notes.append(f"{key}: new text is not representable in the file's original encoding; saved as UTF-8")
    except BaseException as exc:
        rollback_errors = []
        for key in reversed(written):
            try:
                original = originals[key]
                if original is None:
                    paths[key].unlink(missing_ok=True)
                else:
                    # Restore the exact original bytes and mode, not a re-encoding of the decoded text.
                    write_bytes_atomic(paths[key], original, modes.get(key))
            except OSError as rollback_exc:
                rollback_errors.append(f"{key}: {rollback_exc}")
        if not isinstance(exc, Exception):
            raise                                # KeyboardInterrupt / SystemExit: rolled back, now propagate
        detail = f"write failed: {type(exc).__name__}: {exc}"
        if rollback_errors:
            detail += "; rollback incomplete: " + "; ".join(rollback_errors)
        raise EditError(detail) from exc
    return list(work)


def diff_symbols(rel: str, old: str | None, new: str | None) -> dict[str, list[str]]:
    """Symbol-level AST diff between two versions of a file."""
    o = {s.qualname: s for s in (index_source(rel, old).symbols if old else []) if s.kind != "module"}
    n = {s.qualname: s for s in (index_source(rel, new).symbols if new else []) if s.kind != "module"}
    return {"added": sorted(set(n) - set(o)), "removed": sorted(set(o) - set(n)),
            "modified": sorted(q for q in set(o) & set(n) if o[q].body_hash != n[q].body_hash)}


def changed_line_count(old: str | None, new: str | None) -> int:
    d = difflib.unified_diff((old or "").split("\n"), (new or "").split("\n"), lineterm="", n=0)
    return sum(1 for l in d if l[:1] in "+-" and not l.startswith(("+++", "---")))
