"""Heuristic static call/reference graph + reachability, impact, PageRank.

Resolution is best-effort name binding (imports, self-methods, same-file, unique global names).
It is intentionally conservative: ambiguous common names are dropped rather than guessed.
"""
from __future__ import annotations

from collections import defaultdict, deque

from ..textio import read_text
from .store import Index

COMMON = {"forward", "__init__", "get", "set", "update", "append", "items", "keys", "values", "format", "join",
          "split", "run", "main", "apply", "to", "cpu", "cuda", "float", "size", "shape", "copy", "add", "pop",
          "read", "write", "close", "open", "load", "save", "name", "type", "dict", "list", "init", "call",
          "build", "reset", "step", "state", "clone", "view", "mean", "sum", "max", "min", "test"}
IMPLICIT = {"__init__", "__call__", "forward", "__enter__", "__exit__", "__post_init__", "__getitem__", "__len__",
            "__iter__", "__repr__", "__eq__", "__hash__"}


def module_name(file: str) -> str:
    f = file[:-3] if file.endswith(".py") else file
    if f.endswith("/__init__"):
        f = f[: -len("/__init__")]
    return f.replace("/", ".")


class CodeGraph:
    def __init__(self, index: Index):
        self.index = index
        self.out: dict[str, set[str]] = defaultdict(set)
        self.inn: dict[str, set[str]] = defaultdict(set)
        self.build()

    # ---- construction ----------------------------------------------------
    def _abs_module(self, file: str, rec) -> str:
        if rec.level == 0:
            return rec.module
        pkg = file.split("/")[:-1]
        base = pkg[: max(0, len(pkg) - (rec.level - 1))]
        return ".".join(base + ([rec.module] if rec.module else []))

    def build(self):
        idx = self.index
        self.out.clear(), self.inn.clear()
        self.mod_file = {module_name(f): f for f in idx.files}
        self.top: dict[str, dict[str, str]] = defaultdict(dict)
        self.methods: dict[str, dict[str, str]] = defaultdict(dict)
        self.by_name: dict[str, list[str]] = defaultdict(list)
        for s in idx.symbols.values():
            if s.kind == "module":
                continue
            self.by_name[s.name].append(s.id)
            if s.parent is None:
                self.top[s.file][s.name] = s.id
            elif idx.symbols.get(s.parent) and idx.symbols[s.parent].kind == "class":
                self.methods[s.parent][s.name] = s.id
        self.aliases: dict[str, dict[str, tuple[str | None, str]]] = defaultdict(dict)
        self.import_edges: list[tuple[str, str]] = []
        for rec in idx.imports:
            mod = self._abs_module(rec.file, rec)
            tf = self.mod_file.get(mod)
            if rec.name:  # from mod import name  (name may itself be a submodule)
                sub = self.mod_file.get(f"{mod}.{rec.name}" if mod else rec.name)
                if sub:
                    self.aliases[rec.file][rec.alias] = (sub, "")
                    self.import_edges.append((f"{rec.file}::<module>", f"{sub}::<module>"))
                else:
                    self.aliases[rec.file][rec.alias] = (tf, rec.name)
                    if tf:
                        self.import_edges.append((f"{rec.file}::<module>", f"{tf}::<module>"))
            else:
                self.aliases[rec.file][rec.alias] = (self.mod_file.get(rec.module), "")
                if self.mod_file.get(rec.module):
                    self.import_edges.append((f"{rec.file}::<module>", f"{self.mod_file[rec.module]}::<module>"))
        for a, b in self.import_edges:
            self._edge(a, b)
        for s in idx.symbols.values():
            if s.parent:  # nested symbol -> parent is "used by" parent only via refs; keep structure edges out
                pass
            for r in s.refs:
                for t in self._resolve(s, r):
                    if t != s.id:
                        self._edge(s.id, t)

    def _edge(self, a: str, b: str):
        self.out[a].add(b)
        self.inn[b].add(a)

    def _class_of(self, s):
        cur = s
        while cur is not None:
            if cur.kind == "class":
                return cur
            cur = self.index.symbols.get(cur.parent) if cur.parent else None
        return None

    def _lookup_in_file(self, file: str | None, name: str, depth: int = 0) -> str | None:
        if not file or depth > 5:
            return None
        sid = self.top.get(file, {}).get(name)
        if sid:
            return sid
        al = self.aliases.get(file, {}).get(name)  # re-export chase
        if al and al[1]:
            return self._lookup_in_file(al[0], al[1], depth + 1)
        return None

    def deref(self, sid: str, depth: int = 0) -> str:
        """Follow `Alias = Target` module-level aliases to the real definition."""
        s = self.index.symbols.get(sid)
        if s and s.kind == "alias" and depth < 5:
            for t in sorted(self._resolve(s, s.refs[0])):
                if t != sid:
                    return self.deref(t, depth + 1)
        return sid

    def _method_in_mro(self, cls_id: str, name: str, depth: int = 0) -> str | None:
        cls_id = self.deref(cls_id)
        if cls_id not in self.index.symbols or self.index.symbols[cls_id].kind != "class":
            return None
        if name in self.methods.get(cls_id, {}):
            return self.methods[cls_id][name]
        if depth > 3:
            return None
        cls = self.index.symbols[cls_id]
        for b in cls.bases:
            bid = self._lookup_in_file(cls.file, b.split(".")[-1]) or self._lookup_in_file(
                (self.aliases.get(cls.file, {}).get(b.split(".")[0]) or (None, ""))[0], b.split(".")[-1])
            if bid and bid in self.index.symbols and self.index.symbols[bid].kind == "class":
                m = self._method_in_mro(bid, name, depth + 1)
                if m:
                    return m
        return None

    def _resolve(self, s, ref: str) -> set[str]:
        parts = ref.split(".")
        head, last = parts[0], parts[-1]
        res: set[str] = set()
        if head in ("self", "cls"):
            c = self._class_of(s)
            if c and len(parts) >= 2:
                m = self._method_in_mro(c.id, parts[1])
                if m:
                    res.add(m)
            if res or len(parts) == 2:
                return res
        al = self.aliases.get(s.file, {}).get(head)
        if al:
            tf, nm = al
            if tf is None:
                return res  # external library
            if nm:
                sid = self._lookup_in_file(tf, nm)
                if sid:
                    res.add(sid)
                    if len(parts) > 1:
                        m = self._method_in_mro(sid, parts[1])
                        if m:
                            res.add(m)
            elif len(parts) > 1:
                sid = self._lookup_in_file(tf, parts[1])
                if sid:
                    res.add(sid)
                    if len(parts) > 2:
                        m = self._method_in_mro(sid, parts[2])
                        if m:
                            res.add(m)
            return res
        sid = self.top.get(s.file, {}).get(head)
        if sid:
            res.add(sid)
            if len(parts) > 1:
                m = self._method_in_mro(sid, parts[1])
                if m:
                    res.add(m)
            return res
        if len(parts) > 1 and last not in COMMON and len(last) > 3:
            cands = [c for c in self.by_name.get(last, []) if self.index.symbols[c].kind in ("method", "function")]
            if len(cands) > 1:  # prefer definitions the caller's file can actually see (same file / imported modules)
                near = {s.file} | {tf for tf, _ in self.aliases.get(s.file, {}).values() if tf}
                local = [c for c in cands if self.index.symbols[c].file in near]
                cands = local or cands
            if 0 < len(cands) <= 3:
                res.update(cands)
        return res

    # ---- queries ----------------------------------------------------------
    def callers(self, sid: str) -> set[str]:
        return set(self.inn.get(sid, ()))

    def callees(self, sid: str) -> set[str]:
        return set(self.out.get(sid, ()))

    def impact(self, ids, depth: int = 4, cap: int = 3000) -> set[str]:
        seen, q = set(ids), deque((i, 0) for i in ids)
        while q and len(seen) < cap:
            n, d = q.popleft()
            if d >= depth:
                continue
            for c in self.inn.get(n, ()):
                if c not in seen:
                    seen.add(c)
                    q.append((c, d + 1))
        return seen

    def tests_for(self, ids) -> list[str]:
        """Test files ranked by graph distance from the changed symbols."""
        dist: dict[str, int] = {}
        seen, q = set(ids), deque((i, 0) for i in ids)
        while q and len(seen) < 4000:
            n, d = q.popleft()
            s = self.index.symbols.get(n)
            if s and s.is_test:
                dist[s.file] = min(dist.get(s.file, 99), d)
            if d >= 6:
                continue
            for c in self.inn.get(n, ()):
                if c not in seen:
                    seen.add(c)
                    q.append((c, d + 1))
        return [f for f, _ in sorted(dist.items(), key=lambda kv: (kv[1], kv[0]))]

    def pagerank(self, personalization: dict[str, float] | None = None, d: float = 0.85, iters: int = 30):
        nodes = [i for i, s in self.index.symbols.items() if s.kind != "module" and not s.is_test]
        if not nodes:
            return {}
        ns = set(nodes)
        n = len(nodes)
        p = {k: 1.0 / n for k in nodes}
        pers = {k: 1.0 / n for k in nodes}
        if personalization:
            tot = sum(personalization.values()) or 1.0
            pers = {k: 0.3 / n + 0.7 * personalization.get(k, 0.0) / tot for k in nodes}
        outs = {k: [t for t in self.out.get(k, ()) if t in ns] for k in nodes}
        for _ in range(iters):
            new = {k: (1 - d) * pers[k] for k in nodes}
            dangling = sum(p[k] for k in nodes if not outs[k])
            for k in nodes:
                if outs[k]:
                    share = d * p[k] / len(outs[k])
                    for t in outs[k]:
                        new[t] += share
                new[k] += d * dangling * pers[k]
            p = new
        return p

    # ---- reachability --------------------------------------------------------
    def entry_points(self, include_tests: bool, extra=()) -> set[str]:
        idx, ents = self.index, set()
        for s in idx.symbols.values():
            fi = idx.files[s.file]
            if s.kind == "module":
                base = s.file.rsplit("/", 1)[-1]
                if fi.main_guard or s.file.startswith("scripts/") or base == "setup.py":
                    ents.add(s.id)
                if s.is_test and include_tests:
                    ents.add(s.id)
            elif s.is_test and include_tests and (s.name.startswith("test") or s.name.startswith("Test")):
                ents.add(s.id)
        for f in idx.files:  # public API: names re-exported by top-level package __init__
            if f.endswith("/__init__.py") and f.count("/") == 1:
                ents.add(f"{f}::<module>")
                for rec in idx.imports:
                    if rec.file == f and rec.name:
                        sid = self._lookup_in_file(self.aliases[f].get(rec.alias, (None, ""))[0], rec.name)
                        if sid:
                            ents.add(sid)
        import re
        for cfg in ("setup.py", "pyproject.toml", "setup.cfg"):
            p = idx.root / cfg
            if p.exists():
                for mod, fn in re.findall(r"=\s*([A-Za-z_][\w\.]*):([A-Za-z_]\w*)", read_text(p)):
                    sid = self._lookup_in_file(self.mod_file.get(mod), fn)
                    if sid:
                        ents.add(sid)
        for f in idx.files:
            if f.endswith("/__main__.py") or f == "__main__.py":
                ents.add(f"{f}::<module>")
        for e in extra:
            ents.update(s.id for s in idx.find(e))
        return ents

    def reachable(self, entries: set[str]) -> dict[str, str | None]:
        parent: dict[str, str | None] = {e: None for e in entries if e in self.index.symbols}
        q = deque(parent)
        while q:
            n = q.popleft()
            nxt = list(self.out.get(n, ()))
            s = self.index.symbols.get(n)
            if s and s.kind == "class":  # reaching a class reaches its protocol methods
                nxt += [m for nm, m in self.methods.get(n, {}).items() if nm in IMPLICIT]
            for c in nxt:
                if c not in parent:
                    parent[c] = n
                    q.append(c)
        return parent

    def reach_report(self, name: str, extra_entries=()) -> list[dict]:
        prod = self.reachable(self.entry_points(False, extra_entries))
        allr = self.reachable(self.entry_points(True, extra_entries))
        rows = []
        for s in self.index.find(name):
            def chain(par):
                out, cur = [], s.id
                while cur is not None and len(out) < 8:
                    out.append(cur)
                    cur = par.get(cur)
                return list(reversed(out))
            status = "production-reachable" if s.id in prod else ("test-only" if s.id in allr else "unreachable")
            rows.append({"symbol": s.id, "status": status, "path": chain(prod if s.id in prod else allr) if s.id in allr else [],
                         "callers": sorted(self.inn.get(s.id, ()))[:8]})
        return rows

    def dead_code(self, extra_entries=(), min_lines: int = 15) -> list:
        prod = self.reachable(self.entry_points(False, extra_entries))
        allr = self.reachable(self.entry_points(True, extra_entries))
        out = []
        for s in self.index.symbols.values():
            if s.kind in ("class", "function") and not s.is_test and s.id not in prod and s.end_lineno - s.lineno + 1 >= min_lines:
                out.append((("test-only" if s.id in allr else "unreachable"), s))
        return sorted(out, key=lambda t: (t[0], t[1].file, t[1].lineno))
