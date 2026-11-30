"""Search/replace edit protocol with whitespace-tolerant matching and precise failure hints."""
from __future__ import annotations

import difflib
from dataclasses import dataclass
from pathlib import Path

from ..index.symbols import index_source
from ..textio import TextFile, read_file, write_file


class EditError(Exception):
    pass


@dataclass
class Edit:
    file: str
    search: str
    replace: str


def parse_edits(data) -> list[Edit]:
    out = []
    for e in (data or {}).get("edits", []):
        out.append(Edit(str(e["file"]).strip().lstrip("./"), str(e["search"]), str(e["replace"])))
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
    p = (root / rel).resolve()
    if root.resolve() not in p.parents and p != root.resolve():
        raise EditError(f"path escapes repository: {rel}")
    return p


def apply_edits(root: Path, edits: list[Edit], notes: list | None = None) -> list[str]:
    """Apply atomically (all or nothing). Returns changed relative paths. Raises EditError with a repair hint.
    Files keep their own encoding, BOM and newline style (CRLF files match the model's '\\n' search text); only if the
    new text cannot be encoded in the file's encoding is it upgraded to UTF-8, and that is reported in `notes`."""
    work: dict[str, str | None] = {}
    meta: dict[str, TextFile] = {}
    for i, e in enumerate(edits, 1):
        p = _safe_path(root, e.file)
        if e.file not in work:
            tf = read_file(p) if p.exists() else None
            work[e.file] = tf.text if tf else None
            if tf:
                meta[e.file] = tf
        text = work[e.file]
        if text is None:
            if e.search.strip():
                raise EditError(f"edit {i}: file {e.file} does not exist; use an empty `search` to create a new file")
            work[e.file] = e.replace
            continue
        if not e.search.strip():
            raise EditError(f"edit {i}: empty `search` for existing file {e.file}")
        n = text.count(e.search)
        if n == 1:
            work[e.file] = text.replace(e.search, e.replace, 1)
            continue
        if n > 1:
            raise EditError(f"edit {i}: `search` matches {n} places in {e.file}; include more surrounding lines to make it unique")
        lines, s_lines = text.split("\n"), e.search.strip("\n").split("\n")
        hits = _fuzzy(lines, s_lines)
        if len(hits) == 1:
            at = hits[0]
            delta = _indent(lines[at]) - _indent(s_lines[0])
            r_lines = e.replace.strip("\n").split("\n")
            adj = [(" " * delta + l) if (delta > 0 and l.strip()) else (l[min(-delta, _indent(l)):] if delta < 0 else l) for l in r_lines]
            lines[at:at + len(s_lines)] = adj
            work[e.file] = "\n".join(lines)
            continue
        raise EditError(f"edit {i}: `search` not found in {e.file} (copy it EXACTLY from the context). " + _closest(lines, s_lines))
    changed = []
    for f, txt in work.items():
        p = _safe_path(root, f)
        enc, upgraded = write_file(p, meta.get(f) or TextFile("", "utf-8", False, "\n", False), txt)
        if upgraded and notes is not None:
            notes.append(f"{f}: new text is not representable in the file's original encoding; saved as UTF-8")
        changed.append(f)
    return changed


def diff_symbols(rel: str, old: str | None, new: str | None) -> dict[str, list[str]]:
    """Symbol-level AST diff between two versions of a file."""
    o = {s.qualname: s for s in (index_source(rel, old).symbols if old else []) if s.kind != "module"}
    n = {s.qualname: s for s in (index_source(rel, new).symbols if new else []) if s.kind != "module"}
    return {"added": sorted(set(n) - set(o)), "removed": sorted(set(o) - set(n)),
            "modified": sorted(q for q in set(o) & set(n) if o[q].body_hash != n[q].body_hash)}


def changed_line_count(old: str | None, new: str | None) -> int:
    d = difflib.unified_diff((old or "").split("\n"), (new or "").split("\n"), lineterm="", n=0)
    return sum(1 for l in d if l[:1] in "+-" and not l.startswith(("+++", "---")))
