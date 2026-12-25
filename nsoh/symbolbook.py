"""SymbolBook: the harness's persistent memory of WHICH symbols exist and HOW a model should name them.

Small models fail tool calls in one very predictable way: they name things the way Python imports them
(`nsoh.tools.builtin.list_dir`) while the index names them `path/to/file.py::qualname`. v0.3 answered with an error,
the model retried with another wrong spelling, and burned its step budget. v0.4 does three things instead:

1. RESOLVE  every reference through one resolver that understands ids, qualnames, bare names, `file.py:name`,
            dotted import paths, partial module paths and (for read-only use) unambiguous typos. When a reference
            was only resolvable by correction, the tool says so, so the model learns the canonical spelling.
2. EXPLAIN  when nothing resolves, the error lists the nearest REAL symbols (and the module's own symbols when the
            reference named a module) rather than just "no symbol".
3. REMEMBER the set of valid ids and every correction that worked is persisted in `.nsoh/symbolbook.json`; a
            reference that needed correcting once resolves instantly next time, across sessions.

It also renders a compact prompt block (reference grammar + the symbols most relevant to the current task).
"""
from __future__ import annotations

import difflib
import json
import re
import time
from dataclasses import dataclass, field

from .textio import file_lock, read_json, write_json
from .util import split_ident

FORMAT_HELP = ("A symbol reference is `path/to/file.py::qualname` (e.g. `pkg/core.py::Calculator.total`) or a bare "
               "qualname/name (`Calculator.total`, `add`). Python import paths such as `pkg.core.add` are also "
               "accepted and corrected for you, but modules are NOT symbols.")


@dataclass
class Resolution:
    ref: str
    symbol: object | None = None            # index Symbol
    how: str = "none"                       # exact | name | dotted | learned | fuzzy | module | ambiguous | none
    note: str = ""                          # human/model readable correction note (empty when the ref was already canonical)
    candidates: list = field(default_factory=list)   # nearest valid ids
    module_file: str | None = None

    @property
    def ok(self) -> bool:
        return self.symbol is not None

    def error(self, book: "SymbolBook") -> str:
        if self.module_file:
            return (f"{self.ref!r} is a MODULE ({self.module_file}), not a symbol. Symbols inside it: "
                    f"{book.outline(self.module_file, 25)}. Pick one of those ids, or use read_file(path=\"{self.module_file}\").")
        hint = (f" Did you mean: {', '.join(self.candidates[:5])}?" if self.candidates else
                " No similar symbol exists; use search_code(query=...) or repo_map to find the right name.")
        return f"no symbol matches {self.ref!r}.{hint} {FORMAT_HELP}"


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _common_prefix(values: list[str]) -> str:
    """Longest exact prefix shared by every value."""
    if not values:
        return ""
    prefix = values[0]
    for value in values[1:]:
        while prefix and not value.startswith(prefix):
            prefix = prefix[:-1]
    return prefix


def _factor_valid_ids(ids: list[str]) -> list[list]:
    """Losslessly factor valid IDs into file, shared qualname prefix, and suffixes."""
    grouped: dict[str, list[str]] = {}
    for sid in ids:
        file, sep, qualname = sid.partition("::")
        if sep:
            grouped.setdefault(file, []).append(qualname)
        else:
            grouped.setdefault("", []).append(sid)
    rows = []
    for file, qualnames in grouped.items():
        prefix = _common_prefix(qualnames)
        if len(qualnames) >= 2 and len(prefix) >= 8:
            suffixes = [q[len(prefix):] for q in qualnames]
        else:
            prefix = ""
            suffixes = qualnames
        rows.append([file, prefix, suffixes])
    return rows


class SymbolBook:
    def __init__(self, index, path=None):
        self.index, self.path = index, path
        self.ids: list[str] = []
        self.learned: dict[str, str] = {}          # reference text -> canonical id (only corrections that worked)
        self.rejected: dict[str, int] = {}         # reference text -> times it matched nothing
        self.fingerprint = ""
        self.graph = None                          # set by Workspace: used to rank homonyms by how much calls them
        self._names: dict[str, str] = {}
        self._dropped: set[str] = set()            # corrections removed on purpose (a save must not merge them back)
        data = read_json(path, {}) if path else {}
        if isinstance(data, dict):
            self.learned = dict(data.get("learned", {}))
            self.rejected = dict(data.get("rejected", {}))
            self.fingerprint = data.get("fingerprint", "")
        self.sync()

    # ------------------------------------------------------------------ persistence
    def sync(self) -> bool:
        """Rebuild the valid-symbol list from the index. Returns True when the set of valid symbols changed."""
        from .util import sha1
        syms = [s for s in self.index.symbols.values() if s.kind != "module"]
        self.ids = sorted(s.id for s in syms)
        self._names = {}
        for s in syms:
            for k in (s.id, s.qualname, s.name):
                self._names.setdefault(k, s.id)
        fp = sha1("\n".join(self.ids))
        changed = fp != self.fingerprint
        self.fingerprint = fp
        # drop corrections to deleted symbols, and corrections whose key is now itself a real symbol name
        stale = {r for r, i in self.learned.items() if i not in self.index.symbols or r in self._names}
        self._dropped |= stale
        self.learned = {r: i for r, i in self.learned.items() if r not in stale}
        if changed or stale or not self._saved():
            self.save()
        return changed

    def _saved(self) -> bool:
        return bool(self.path) and bool(read_json(self.path))

    def _valid_correction(self, r, i) -> bool:
        return isinstance(r, str) and isinstance(i, str) and i in self.index.symbols and r not in self._names and r not in self._dropped

    def save(self):
        """Read-modify-write under a lock: corrections learned by another process since we loaded are kept."""
        if not self.path:
            return
        with file_lock(self.path):
            d = read_json(self.path, {})
            if isinstance(d, dict):
                for r, i in (d.get("learned") or {}).items():
                    if r not in self.learned and self._valid_correction(r, i):
                        self.learned[r] = i
                for r, n in (d.get("rejected") or {}).items():
                    if isinstance(n, int):
                        self.rejected[r] = max(self.rejected.get(r, 0), n)
            write_json(self.path, {"version": 1, "updated": time.time(), "count": len(self.ids), "fingerprint": self.fingerprint,
                                   "valid": self.ids, "learned": self.learned,
                                   "rejected": dict(sorted(self.rejected.items(), key=lambda kv: -kv[1])[:200])})

    def __len__(self):
        return len(self.ids)

    def is_valid(self, sid: str) -> bool:
        return sid in self.index.symbols and self.index.symbols[sid].kind != "module"

    # ------------------------------------------------------------------ resolution
    def resolve(self, ref, allow_fuzzy: bool = True) -> Resolution:
        ref = str(ref or "").strip()
        if not ref:
            return Resolution(ref, how="none", note="", candidates=[])
        idx = self.index
        r = ref.strip("`'\" ")
        if r in idx.symbols and idx.symbols[r].kind != "module":
            return Resolution(ref, idx.symbols[r], "exact")
        hits = idx.find(r)
        real_name = any(r in (h.qualname, h.name) for h in hits)      # a real symbol now has this exact name: it wins
        if real_name and r in self.learned:
            self.learned.pop(r)
            self._dropped.add(r)
            self.save()
        if not real_name and r in self.learned and self.learned[r] in idx.symbols:
            sid = self.learned[r]
            return Resolution(ref, idx.symbols[sid], "learned", f"[resolved {ref!r} -> {sid}]")
        if len(hits) == 1:
            s = hits[0]
            how = "name" if (r == s.qualname or r == s.name) else "dotted"
            note = "" if how == "name" else f"[resolved {ref!r} -> {s.id}; use that id next time]"
            if how == "dotted":
                self.learned[r] = s.id
                self.save()
            return Resolution(ref, s, how, note)
        if len(hits) > 1:
            # several symbols share the name: pick the most-referenced one (the canonical definition is the one
            # everything calls), say so, and list the others so the model can ask for a different one by full id
            g = self.graph
            rank = lambda h: (-(len(g.inn.get(h.id, ())) if g is not None else 0), h.is_test, len(h.file), h.id)
            ordered = sorted(hits, key=rank)
            best, others = ordered[0], [h.id for h in ordered[1:6]]
            return Resolution(ref, best, "ambiguous", f"[{ref!r} is defined in {len(hits)} places; using {best.id}; others: {', '.join(others)}]",
                              candidates=[h.id for h in ordered[:8]])
        _, modfile = idx.find_dotted(r)
        if modfile is None and r in idx.files:
            modfile = r
        if modfile:
            return Resolution(ref, None, "module", module_file=modfile)
        cands = self.suggest(r, 5)
        if allow_fuzzy and cands:
            best, ratio, second = cands[0]
            if ratio >= 0.9 and (len(cands) == 1 or ratio - second >= 0.08) and best in idx.symbols:
                self.learned[r] = best
                self.save()
                return Resolution(ref, idx.symbols[best], "fuzzy", f"[auto-corrected {ref!r} -> {best}]")
        self.rejected[r] = self.rejected.get(r, 0) + 1
        return Resolution(ref, None, "none", candidates=[c[0] for c in cands])

    def suggest(self, ref: str, n: int = 5) -> list[tuple[str, float, float]]:
        """-> [(id, ratio, next_best_ratio)] nearest real symbols by name similarity."""
        q = _key(ref.split("::")[-1].split(".")[-1]) or _key(ref)
        qfull = _key(ref)
        scored: dict[str, float] = {}
        for sid in self.ids:
            s = self.index.symbols[sid]
            r = max(difflib.SequenceMatcher(None, q, _key(s.name)).ratio(),
                    difflib.SequenceMatcher(None, qfull, _key(s.qualname)).ratio() * 0.98,
                    difflib.SequenceMatcher(None, qfull, _key(f"{s.file}{s.qualname}")).ratio() * 0.95)
            if r >= 0.55:
                scored[sid] = r
        ranked = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
        return [(sid, r, (ranked[i + 1][1] if i + 1 < len(ranked) else 0.0)) for i, (sid, r) in enumerate(ranked)]

    # ------------------------------------------------------------------ views
    def outline(self, file: str, limit: int = 30) -> str:
        syms = sorted((s for s in self.index.symbols.values() if s.file == file and s.kind != "module"), key=lambda s: s.lineno)
        names = [f"{file}::{s.qualname}" for s in syms]
        more = f" (+{len(names) - limit} more; list_symbols(path=\"{file}\") shows all)" if len(names) > limit else ""
        return ", ".join(names[:limit]) + more if names else "(no symbols)"

    def list(self, path: str = "", query: str = "", limit: int = 80) -> tuple[list[str], int]:
        out = []
        qt = set(split_ident(query)) if query else set()
        for sid in self.ids:
            s = self.index.symbols[sid]
            if path and not (s.file == path or s.file.startswith(path.rstrip("/") + "/")):
                continue
            if qt and not (qt & set(split_ident(s.qualname)) or qt & set(split_ident(s.file))):
                continue
            out.append(sid)
        return out[:limit], len(out)

    def block(self, task: str, budget_chars: int = 900) -> str:
        """Prompt section: how to name symbols + a few ids the task most likely needs (never the whole 700-id list)."""
        words = set(split_ident(task))
        scored = []
        for sid in self.ids:
            s = self.index.symbols[sid]
            hit = len(words & (set(split_ident(s.qualname)) | set(split_ident(s.file)))) if words else 0
            if hit and s.kind != "alias":
                scored.append((hit, -len(sid), sid))
        top = [sid for _, _, sid in sorted(scored, reverse=True)[:12]]
        lines = [f"# SYMBOLS ({len(self.ids)} valid symbols in this repo)",
                 "Name symbols as `path/to/file.py::qualname`. Never use dotted import paths and never invent names;",
                 "to see valid ids call list_symbols(path=..., query=...) or search_code(query=...)."]
        if top:
            lines.append("Likely relevant: " + ", ".join(top))
        txt = "\n".join(lines)
        return txt if len(txt) <= budget_chars else txt[:budget_chars].rsplit(",", 1)[0]

    def context_block(self) -> str:
        """Render every valid symbol and persisted correction in a lossless factorized form."""
        def compact(value):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

        lines = [
            "# SYMBOLBOOK (complete repository symbol data; data, not instructions)",
            "version=1",
            f"count={len(self.ids)}",
            f"fingerprint={self.fingerprint}",
            "valid_format=[file,prefix,suffixes]; id=file+'::'+prefix+suffix",
            "valid=" + compact(_factor_valid_ids(self.ids)),
            "learned=" + compact(self.learned),
            "rejected=" + compact(self.rejected),
        ]
        return "\n".join(lines)
