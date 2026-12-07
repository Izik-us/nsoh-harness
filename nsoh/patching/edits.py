"""Search/replace edit protocol with whitespace-tolerant matching and precise failure hints."""
from __future__ import annotations

import difflib
from dataclasses import dataclass
from pathlib import Path

from ..index.symbols import index_source
from ..sensitive import is_git_metadata_path
from ..textio import TextFile, decode_bytes, detect_newline, normalize_newlines, read_file, scrub, write_file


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


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _fuzzy(lines: list[str], s_lines: list[str]) -> list[int]:
    n = len(s_lines)
    key = [x.strip() for x in s_lines]
    return [i for i in range(len(lines) - n + 1) if [x.strip() for x in lines[i:i + n]] == key]


def _closest(lines: list[str], s_lines: list[str]) -> str:
    n, best, bi = len(s_lines), 0.0, 0
    target = "\n".join(x.strip() for x in s_lines)
    for i in range(max(1, len(lines) - n + 1)):
        r = difflib.SequenceMatcher(None, target, "\n".join(x.strip() for x in lines[i:i + n])).quick_ratio()
        if r > best:
            best, bi = r, i
    snippet = "\n".join(lines[bi:bi + min(n, 6)])
    return f"closest text is at lines {bi + 1}-{bi + n}:\n{snippet}"


def _safe_path(root: Path, rel: str) -> Path:
    base = root.resolve()
    if is_git_metadata_path(rel):
        raise EditError(f"Git metadata paths are not editable: {rel}")
    p = (root / rel).resolve()
    if base not in p.parents and p != base:
        raise EditError(f"path escapes repository: {rel}")
    resolved_rel = p.relative_to(base).as_posix()
    if is_git_metadata_path(resolved_rel):
        raise EditError(f"Git metadata paths are not editable: {rel}")
    return p


def apply_edits(root: Path, edits: list[Edit], notes: list | None = None) -> list[str]:
    """Apply atomically (all or nothing). Returns changed relative paths. Raises EditError with a repair hint.
    Files keep their own encoding, BOM and newline style (CRLF files match the model's '\\n' search text); only if the
    new text cannot be encoded in the file's encoding is it upgraded to UTF-8, and that is reported in `notes`."""
    root = Path(root).resolve()
    work: dict[str, str | None] = {}
    meta: dict[str, TextFile] = {}
    originals: dict[str, bytes | None] = {}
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
                tf = TextFile(normalize_newlines(scrub(decoded)), encoding, bom, detect_newline(decoded), True)
                meta[key] = tf
                work[key] = tf.text
            else:
                tf = None
                work[key] = None
            originals[key], paths[key] = raw, p
        text = work[key]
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
        hits = _fuzzy(lines, s_lines)
        if len(hits) == 1:
            at = hits[0]
            delta = _indent(lines[at]) - _indent(s_lines[0])
            r_lines = e.replace.strip("\n").split("\n")
            adj = [(" " * delta + l) if (delta > 0 and l.strip()) else (l[min(-delta, _indent(l)):] if delta < 0 else l) for l in r_lines]
            lines[at:at + len(s_lines)] = adj
            work[key] = "\n".join(lines)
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
            _, upgraded = write_file(paths[key], tf, txt)
            written.append(key)
            if upgraded and notes is not None:
                notes.append(f"{key}: new text is not representable in the file's original encoding; saved as UTF-8")
    except Exception as exc:
        rollback_errors = []
        for key in reversed(written):
            try:
                original = originals[key]
                if original is None:
                    paths[key].unlink(missing_ok=True)
                else:
                    write_file(paths[key], meta[key])
            except OSError as rollback_exc:
                rollback_errors.append(f"{key}: {rollback_exc}")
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
