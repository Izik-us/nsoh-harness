"""Incremental, content-hash-keyed symbol index persisted in SQLite."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import sqlite3
from pathlib import Path

from ..adapters.base import LanguageAdapter
from ..adapters.registry import default_adapters, detect_adapter
from ..utilities.sensitive import DEFAULT_SENSITIVE_EXCLUDES, is_sensitive_path
from ..utilities.textio import read_text
from ..utilities.util import sha1
from .symbols import FileIndex, Symbol, index_source

SKIP_DIRS = {".git", ".nsoh", "__pycache__", "node_modules", ".venv", "venv", "build", "dist", ".tox",
             ".mypy_cache", ".pytest_cache", ".ruff_cache", "site-packages", ".eggs"}
MAX_FILE_BYTES = 1_500_000
SCHEMA_VERSION = "3"   # bump whenever FileIndex/Symbol content changes; a mismatching cache is rebuilt


def index_counts(stats: dict) -> tuple[int, int]:
    """Return combined Python + adapter file and symbol counts."""
    return (
        int(stats.get("files", 0) or 0) + int(stats.get("language_files", 0) or 0),
        int(stats.get("symbols", 0) or 0) + int(stats.get("language_symbols", 0) or 0),
    )


class Index:
    def __init__(self, root, db_path, ignore=(), skip_dirs=(), sensitive_excludes=None):
        self.root, self.ignore, self.skip_dirs = Path(root), list(ignore), set(skip_dirs)
        self.sensitive_excludes = tuple(dict.fromkeys(
            [*DEFAULT_SENSITIVE_EXCLUDES, *(sensitive_excludes or ())]
        ))
        self.db = sqlite3.connect(str(db_path), timeout=30)
        # One cache file is shared by the repository view and every sandbox view (and by concurrent processes), so rows
        # are keyed by (path, content hash): views whose copies of a file differ never overwrite or delete each other's rows.
        self.db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        row = self.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        if row is None or row[0] != SCHEMA_VERSION:
            self.db.execute("DROP TABLE IF EXISTS files")
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('schema', ?)", (SCHEMA_VERSION,))
        self.db.execute("CREATE TABLE IF NOT EXISTS files(path TEXT, sha TEXT, data TEXT, PRIMARY KEY(path, sha))")
        self.db.commit()
        self.files: dict[str, FileIndex] = {}
        self.symbols: dict[str, Symbol] = {}
        self.imports: list = []
        self.stats: dict = {}
        self.adapters = default_adapters()
        self.language_files: dict[str, object] = {}
        self.language_symbols: dict[str, list] = {}
        self.language_dependencies: list[dict] = []
        self.language_metadata: dict[str, dict] = {}
        # Language-neutral view over Python and every registered adapter symbol.
        self.symbol_catalog: dict[str, dict] = {}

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

    def _walk_languages(self):
        """Yield supported non-Python source files for the language-adapter index."""
        supported = {ext.lower() for adapter in self.adapters for ext in adapter.extensions}
        supported.discard(".py")
        supported_names = {name.casefold() for adapter in self.adapters
                           for name in getattr(adapter, "filenames", ())}
        for dp, dn, fn in os.walk(self.root):
            dn[:] = sorted(d for d in dn if d not in SKIP_DIRS and d not in self.skip_dirs
                           and not d.endswith(".egg-info")
                           and not is_sensitive_path((Path(dp) / d).relative_to(self.root), self.sensitive_excludes))
            for name in sorted(fn):
                if Path(name).suffix.lower() not in supported and name.casefold() not in supported_names:
                    continue
                path = Path(dp) / name
                rel = path.relative_to(self.root).as_posix()
                if is_sensitive_path(rel, self.sensitive_excludes) or any(
                        fnmatch.fnmatch(rel, pattern) for pattern in self.ignore):
                    continue
                try:
                    if path.stat().st_size > MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                yield rel, path

    def update(self) -> dict:
        cached = set(self.db.execute("SELECT path, sha FROM files"))
        seen, changed, files = set(), 0, {}
        for rel, p in self._walk():
            seen.add(rel)
            try:
                text = read_text(p)
            except OSError:
                continue
            sha = sha1(text)
            if (rel, sha) in cached:
                try:
                    data = self.db.execute("SELECT data FROM files WHERE path=? AND sha=?", (rel, sha)).fetchone()[0]
                    files[rel] = FileIndex.from_json(json.loads(data))
                    continue
                except Exception:   # unreadable cache row: reindex the file
                    pass
            try:
                fi = index_source(rel, text)
                data = json.dumps(fi.to_json())
            except Exception as exc:   # one pathological file must not stop the whole index
                fi = FileIndex(rel, sha, text.count("\n") + 1, [], [], False,
                               f"index failed: {type(exc).__name__}: {str(exc)[:200]}")
                data = json.dumps(fi.to_json())
            files[rel] = fi
            self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?)", (rel, sha, data))
            changed += 1
        # Other views may still need rows this view no longer has, so nothing is deleted by path; only versions of a
        # path beyond the newest few are pruned.
        self.db.execute("DELETE FROM files WHERE rowid IN (SELECT rowid FROM (SELECT rowid, ROW_NUMBER() OVER "
                        "(PARTITION BY path ORDER BY rowid DESC) AS rn FROM files) WHERE rn > 4)")
        self.db.commit()
        self.files = files
        self.symbols = {s.id: s for fi in files.values() for s in fi.symbols}
        self.imports = [i for fi in files.values() for i in fi.imports]
        language_files, language_symbols, language_metadata, sources = {}, {}, {}, {}
        for rel, path in self._walk_languages():
            adapter = detect_adapter(path, self.adapters)
            if adapter is None:
                continue
            try:
                source = read_text(path)
                sources[rel] = source
                parsed = adapter.parse(path, source)
                language_metadata[rel] = parsed.data if isinstance(parsed.data, dict) else {}
                language_files[rel] = {"language": adapter.language, "ok": parsed.ok,
                                       "diagnostics": list(parsed.diagnostics),
                                       "capabilities": adapter.capabilities()}
                if not parsed.ok:
                    language_symbols[rel] = []
                elif type(adapter).symbols is LanguageAdapter.symbols:   # default symbols() re-parses: reuse
                    language_symbols[rel] = list(parsed.symbols)
                else:
                    language_symbols[rel] = adapter.symbols(path, source)
            except Exception as exc:   # isolate each file: record the error and continue
                language_files[rel] = {"language": adapter.language, "ok": False,
                                       "diagnostics": [f"index failed: {type(exc).__name__}: {exc}"],
                                       "capabilities": adapter.capabilities()}
                language_symbols[rel] = []
                language_metadata[rel] = {}
        self.language_files, self.language_symbols = language_files, language_symbols
        self.language_metadata = language_metadata
        # Normalize every adapter symbol into one cross-language catalog. Keep the original
        # SymbolMetadata object and metadata so language-specific details are never discarded.
        catalog: dict[str, dict] = {}
        for rel, file_symbols in language_symbols.items():
            language = language_files.get(rel, {}).get("language", "unknown")
            for item in file_symbols:
                qualified = item.metadata.get("qualified_name", item.name)
                symbol_id = f"{rel}::{qualified}"
                catalog[symbol_id] = {
                    "id": symbol_id, "file": rel, "language": language,
                    "name": item.name, "qualified_name": qualified, "kind": item.kind,
                    "parent": item.parent, "lineno": item.lineno,
                    "end_lineno": item.end_lineno, "metadata": dict(item.metadata),
                    "source": "adapter",
                }
        for item in self.symbols.values():
            catalog[item.id] = {
                "id": item.id, "file": item.file, "language": "python",
                "name": item.name, "qualified_name": item.qualname, "kind": item.kind,
                "parent": item.parent, "lineno": item.lineno,
                "end_lineno": item.end_lineno,
                "metadata": {"signature": item.signature, "doc": item.doc,
                             "params": item.params, "refs": item.refs,
                             "bases": item.bases, "decorators": item.decorators},
                "source": "python-ast",
            }
        self.symbol_catalog = catalog
        known = set(language_files) | set(files)
        dependencies = []
        candidates = ("", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".c", ".h",
                      ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".m", ".lua", ".rs", ".go",
                      ".java", ".cs", ".kt", ".kts", ".swift", ".rb", ".php", ".r", ".jl",
                      ".sql", ".sh", ".bash", ".ex", ".exs", ".hs", ".ml", ".mli",
                      ".scala", ".sc", ".dart", ".zig", ".html", ".css", ".scss",
                      ".json", ".yaml", ".yml", ".toml", ".xml", ".md", ".proto",
                      ".graphql", ".gql", ".hcl", ".tf", ".nix", ".vue", ".svelte")
        for rel in language_files:
            source = sources.get(rel)
            if source is None:
                continue
            language = language_files[rel]["language"]
            if language in {"javascript", "typescript"}:
                specifiers = re.findall(
                    r"""(?:\bfrom\s*|\bimport\s*(?:\(\s*)?|\brequire\s*\(\s*)['"]([^'"]+)['"]""",
                    source,
                )
            elif language in {"c", "cpp"}:
                specifiers = re.findall(r"""^\s*#\s*include\s*"([^"]+)" """.rstrip(), source, re.M)
            elif language == "matlab":
                specifiers = re.findall(r"(?m)^\\s*import\\s+([A-Za-z_]\\w*(?:\\.[A-Za-z_]\\w*)*)", source)
            else:
                specifiers = language_metadata.get(rel, {}).get("imports", [])
            for specifier in specifiers:
                target = None
                confidence = "heuristic"
                if language in {"javascript", "typescript", "c", "cpp"} and (
                        specifier.startswith(".") or language in {"c", "cpp"}):
                    base = (Path(rel).parent / specifier).as_posix()
                    options = [base] if Path(base).suffix else [base + ext for ext in candidates if ext]
                    target = next((Path(option).as_posix() for option in options
                                   if Path(option).as_posix() in known), None)
                elif str(specifier).startswith((".", "/")):
                    confidence = "tree-sitter"
                    base = (Path(rel).parent / str(specifier)).as_posix()
                    options = [base] if Path(base).suffix else [base + ext for ext in candidates if ext]
                    target = next((Path(option).as_posix() for option in options
                                   if Path(option).as_posix() in known), None)
                elif language_metadata.get(rel, {}).get("imports"):
                    confidence = language_metadata[rel].get("import_confidence", "tree-sitter")
                if language == "lua":
                    confidence = language_metadata.get(rel, {}).get("import_confidence", "lexical")
                    module_path = str(specifier)
                    if not module_path.startswith((".", "/")):
                        module_path = module_path.replace(".", "/")
                    relative_base = (Path(rel).parent / module_path).as_posix()
                    options = [relative_base + ".lua", (Path(relative_base) / "init.lua").as_posix(),
                               module_path + ".lua", (Path(module_path) / "init.lua").as_posix()]
                    target = next((Path(option).as_posix() for option in options
                                   if Path(option).as_posix() in known), target)
                dependencies.append({"source": rel, "specifier": str(specifier), "target": target,
                                     "kind": "imports", "confidence": confidence,
                                     "resolution": "resolved" if target else "unresolved"})
        self.language_dependencies = dependencies
        self.stats = {"files": len(files), "symbols": len(self.symbols), "reindexed": changed,
                      "language_files": len(language_files),
                      "language_symbols": sum(len(items) for items in language_symbols.values()),
                      "language_dependencies": len(dependencies),
                      "language_errors": [f"{path}: {'; '.join(data['diagnostics'])}"
                                          for path, data in language_files.items() if not data["ok"]],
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
        if not q:
            return []
        if q in self.symbols:
            return [self.symbols[q]]
        syms = [s for s in self.symbols.values() if s.kind != "module"]
        qid = q.replace(":", "::", 1) if "::" not in q and ":" in q else q

        def suffix(full: str, part: str) -> bool:   # suffix match must start at a name boundary (. : /)
            return full == part or (full.endswith(part) and full[-len(part) - 1] in ".:/")

        preds = [lambda s: s.qualname == q, lambda s: s.name == q]
        if len(q) >= 3:   # short fragments only match exactly
            preds.append(lambda s: suffix(f"{s.file}::{s.qualname}", q) or suffix(s.id, qid))
        for pred in preds:
            hit = [s for s in syms if pred(s)]
            if hit:
                nt = [s for s in hit if not s.is_test]
                return nt or hit
        if len(q) < 3:
            return []
        hit, _ = self.find_dotted(q)
        return hit

    def homonyms(self, name: str, kinds=("class", "function")) -> list[Symbol]:
        return [s for s in self.symbols.values() if s.name == name and s.kind in kinds and not s.is_test]

    def children(self, sym_id: str) -> list[Symbol]:
        return [s for s in self.symbols.values() if s.parent == sym_id]
