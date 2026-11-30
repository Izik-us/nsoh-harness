"""Incremental, content-hash-keyed symbol index persisted in SQLite."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import sqlite3
from pathlib import Path

from ..sensitive import DEFAULT_SENSITIVE_EXCLUDES, is_sensitive_path
from ..textio import read_text
from ..util import sha1
from .symbols import FileIndex, Symbol, index_source

SKIP_DIRS = {".git", ".nsoh", "__pycache__", "node_modules", ".venv", "venv", "build", "dist", ".tox",
             ".mypy_cache", ".pytest_cache", ".ruff_cache", "site-packages", ".eggs"}
MAX_FILE_BYTES = 1_500_000


class Index:
    def __init__(self, root, db_path, ignore=(), skip_dirs=(), sensitive_excludes=None):
        self.root, self.ignore, self.skip_dirs = Path(root), list(ignore), set(skip_dirs)
        self.sensitive_excludes = tuple(dict.fromkeys(
            [*DEFAULT_SENSITIVE_EXCLUDES, *(sensitive_excludes or ())]
        ))
        self.db = sqlite3.connect(str(db_path))
        self.db.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, sha TEXT, data TEXT)")
        self.files: dict[str, FileIndex] = {}
        self.symbols: dict[str, Symbol] = {}
        self.imports: list = []
        self.stats: dict = {}

    def close(self):
        self.db.close()

    def _walk(self):
        for dp, dn, fn in os.walk(self.root):
            dn[:] = sorted(d for d in dn if d not in SKIP_DIRS and d not in self.skip_dirs and not d.endswith(".egg-info")
                           and not is_sensitive_path((Path(dp) / d).relative_to(self.root), self.sensitive_excludes))
            for f in sorted(fn):
                if not f.endswith(".py"):
                    continue
                p = Path(dp) / f
                rel = p.relative_to(self.root).as_posix()
                if is_sensitive_path(rel, self.sensitive_excludes) or any(fnmatch.fnmatch(rel, g) for g in self.ignore):
                    continue
                try:
                    if p.stat().st_size > MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                yield rel, p

    def update(self) -> dict:
        cached = dict(self.db.execute("SELECT path, sha FROM files"))
        seen, changed, files = set(), 0, {}
        for rel, p in self._walk():
            seen.add(rel)
            try:
                text = read_text(p)
            except OSError:
                continue
            sha = sha1(text)
            if cached.get(rel) == sha:
                data = self.db.execute("SELECT data FROM files WHERE path=?", (rel,)).fetchone()[0]
                files[rel] = FileIndex.from_json(json.loads(data))
            else:
                fi = index_source(rel, text)
                files[rel] = fi
                self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?)", (rel, sha, json.dumps(fi.to_json())))
                changed += 1
        for gone in set(cached) - seen:
            self.db.execute("DELETE FROM files WHERE path=?", (gone,))
        self.db.commit()
        self.files = files
        self.symbols = {s.id: s for fi in files.values() for s in fi.symbols}
        self.imports = [i for fi in files.values() for i in fi.imports]
        self.stats = {"files": len(files), "symbols": len(self.symbols), "reindexed": changed,
                      "parse_errors": [f"{f.file}: {f.error}" for f in files.values() if f.error]}
        return self.stats

    # ---- accessors -------------------------------------------------------
    def read_lines(self, rel: str) -> list[str]:
        return read_text(self.root / rel).split("\n")

    def source(self, sym: Symbol) -> str:
        return "\n".join(self.read_lines(sym.file)[sym.lineno - 1: sym.end_lineno])

    # ---- symbol resolution --------------------------------------------------------------------------
    def module_files(self) -> dict[str, str]:
        """dotted module name -> file ('nsoh.tools.builtin' -> 'nsoh/tools/builtin.py'; packages map to __init__.py)."""
        out = {}
        for f in self.files:
            m = f[:-3] if f.endswith(".py") else f
            if m.endswith("/__init__"):
                m = m[: -len("/__init__")]
            out[m.replace("/", ".")] = f
        return out

    def find_dotted(self, ref: str) -> tuple[list[Symbol], str | None]:
        """Resolve import-path style references: `nsoh.tools.builtin.list_dir`, `nsoh/tools/builtin.list_dir`,
        `tools.builtin.list_dir`, `builtin.list_dir`, `nsoh.tools.builtin` (-> module, second value is its file)."""
        q = ref.strip().strip("`'\"").replace("()", "")
        q = re.sub(r"\.py(?=[.:/]|$)", "", q.replace("::", ".").replace(":", ".").replace("/", ".").replace("\\", "."))
        parts = [p for p in q.split(".") if p]
        if not parts:
            return [], None
        mods = self.module_files()
        for k in range(len(parts), 0, -1):                      # longest exact module prefix first
            f = mods.get(".".join(parts[:k]))
            if f:
                rest = ".".join(parts[k:])
                if not rest:
                    return [], f
                s = self.symbols.get(f"{f}::{rest}")
                if s:
                    return [s], None
        for k in range(len(parts) - 1, 0, -1):                   # partial module path (suffix of a real module name)
            mod, rest = ".".join(parts[:k]), ".".join(parts[k:])
            hits = [self.symbols[f"{f}::{rest}"] for m, f in mods.items()
                    if (m == mod or m.endswith("." + mod)) and f"{f}::{rest}" in self.symbols]
            nt = [h for h in hits if not h.is_test]
            if nt or hits:
                return (nt or hits), None
        return [], None

    def find(self, query: str) -> list[Symbol]:
        """Resolve a user/model-provided reference to symbols: id, qualname, name, path suffix, or dotted import path."""
        q = query.strip().replace("`", "")
        if q.endswith("()"):
            q = q[:-2]
        if q in self.symbols:
            return [self.symbols[q]]
        syms = [s for s in self.symbols.values() if s.kind != "module"]
        for pred in (lambda s: s.qualname == q, lambda s: s.name == q,
                     lambda s: f"{s.file}::{s.qualname}".endswith(q) or s.id.endswith(q.replace(":", "::", 1) if "::" not in q and ":" in q else q)):
            hit = [s for s in syms if pred(s)]
            if hit:
                nt = [s for s in hit if not s.is_test]
                return nt or hit
        hit, _ = self.find_dotted(q)
        return hit

    def homonyms(self, name: str, kinds=("class", "function")) -> list[Symbol]:
        return [s for s in self.symbols.values() if s.name == name and s.kind in kinds and not s.is_test]

    def children(self, sym_id: str) -> list[Symbol]:
        return [s for s in self.symbols.values() if s.parent == sym_id]
