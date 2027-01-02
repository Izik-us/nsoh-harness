"""AST symbol extraction. Pure stdlib; one FileIndex per .py file."""
from __future__ import annotations

import ast
import re
from dataclasses import asdict, dataclass, field

from ..utilities.pysafe import parse_python
from ..utilities.util import sha1

_TEST_RE = re.compile(r"(^|/)(tests?)/|(^|/)test_[^/]*\.py$|_test\.py$|(^|/)conftest\.py$")


@dataclass
class Symbol:
    id: str
    file: str
    kind: str                  # module | class | function | method
    name: str
    qualname: str
    parent: str | None
    lineno: int                # first line incl. decorators
    end_lineno: int
    signature: str
    doc: str
    refs: list = field(default_factory=list)
    bases: list = field(default_factory=list)
    decorators: list = field(default_factory=list)
    params: list = field(default_factory=list)
    body_hash: str = ""
    is_test: bool = False
    is_public: bool = True


@dataclass
class ImportRec:
    file: str
    module: str
    name: str
    alias: str
    level: int


@dataclass
class FileIndex:
    file: str
    sha: str
    loc: int
    symbols: list
    imports: list
    main_guard: bool = False
    error: str = ""

    def to_json(self) -> dict:
        return {"file": self.file, "sha": self.sha, "loc": self.loc, "main_guard": self.main_guard,
                "error": self.error, "symbols": [asdict(s) for s in self.symbols],
                "imports": [asdict(i) for i in self.imports]}

    @classmethod
    def from_json(cls, d: dict) -> "FileIndex":
        return cls(d["file"], d["sha"], d["loc"], [Symbol(**s) for s in d["symbols"]],
                   [ImportRec(**i) for i in d["imports"]], d.get("main_guard", False), d.get("error", ""))


def is_test_file(path: str) -> bool:
    return bool(_TEST_RE.search(path))


def _chain(n: ast.AST) -> str | None:
    parts = []
    while isinstance(n, ast.Attribute):
        parts.append(n.attr)
        n = n.value
    if isinstance(n, ast.Name):
        parts.append(n.id)
        return ".".join(reversed(parts))
    return None


class _Refs(ast.NodeVisitor):
    def __init__(self):
        self.refs: set[str] = set()

    def visit_Name(self, n):
        if isinstance(n.ctx, ast.Load):
            self.refs.add(n.id)

    def visit_Attribute(self, n):
        c = _chain(n)
        if c:
            self.refs.add(c)
        else:
            self.refs.add(n.attr)
            self.visit(n.value)


def _collect(nodes) -> list[str]:
    v = _Refs()
    for n in nodes:
        if n is not None:
            v.visit(n)
    return sorted(v.refs)


def _params(fn, in_class: bool) -> list[dict]:
    a, out = fn.args, []
    pos = a.posonlyargs + a.args
    defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
    for arg, d in zip(pos, defaults):
        out.append({"name": arg.arg, "kind": "pos", "default": d is not None})
    if a.vararg:
        out.append({"name": a.vararg.arg, "kind": "vararg", "default": True})
    for arg, d in zip(a.kwonlyargs, a.kw_defaults):
        out.append({"name": arg.arg, "kind": "kwonly", "default": d is not None})
    if a.kwarg:
        out.append({"name": a.kwarg.arg, "kind": "kwarg", "default": True})
    if in_class and out and out[0]["name"] in ("self", "cls"):
        out = out[1:]
    return out


def _first_line(doc: str | None) -> str:
    return (doc or "").strip().split("\n")[0][:140]


def index_source(rel: str, src: str) -> FileIndex:
    try:
        return _index_source(rel, src)
    except (ValueError, RecursionError, MemoryError) as e:   # null bytes (3.10/3.11), pathological nesting
        return FileIndex(rel, sha1(src), src.count("\n") + 1, [], [], False, f"{type(e).__name__}: {str(e)[:200]}")


def _merge_repeated(symbols: list, lines: list) -> list:
    """Property setters, overloads and conditional definitions share one id: keep one symbol spanning them all."""
    out: dict[str, Symbol] = {}
    for s in symbols:
        first = out.get(s.id)
        if first is None:
            out[s.id] = s
            continue
        first.lineno, first.end_lineno = min(first.lineno, s.lineno), max(first.end_lineno, s.end_lineno)
        first.refs = sorted(set(first.refs) | set(s.refs))
        first.decorators = first.decorators + [d for d in s.decorators if d not in first.decorators]
        first.body_hash = sha1("\n".join(lines[first.lineno - 1: first.end_lineno]))
    return list(out.values())


def _index_source(rel: str, src: str) -> FileIndex:
    sha, loc = sha1(src), src.count("\n") + 1
    test_file = is_test_file(rel)
    try:
        tree = parse_python(src)
    except SyntaxError as e:
        return FileIndex(rel, sha, loc, [], [], False, f"SyntaxError line {e.lineno}: {e.msg}")
    lines = src.split("\n")
    symbols: list[Symbol] = []
    imports: list[ImportRec] = []

    def start(node) -> int:
        return min([node.lineno] + [d.lineno for d in node.decorator_list])

    def seg_hash(node) -> str:
        return sha1("\n".join(lines[start(node) - 1: node.end_lineno]))

    def walk(body, parent: Symbol | None):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                in_cls = parent is not None and parent.kind == "class"
                qual = f"{parent.qualname}.{node.name}" if parent and parent.kind != "module" else node.name
                try:
                    args = ast.unparse(node.args)
                except Exception:
                    args = "..."
                ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
                sig = f"{'async ' if isinstance(node, ast.AsyncFunctionDef) else ''}def {node.name}({args[:220]}){ret[:60]}"
                s = Symbol(
                    id=f"{rel}::{qual}", file=rel, kind="method" if in_cls else "function", name=node.name,
                    qualname=qual, parent=parent.id if parent and parent.kind != "module" else None,
                    lineno=start(node), end_lineno=node.end_lineno or node.lineno, signature=sig, doc=_first_line(ast.get_docstring(node)),
                    refs=_collect(list(node.decorator_list) + [node.args, node.returns] + node.body),
                    decorators=[ast.unparse(d)[:60] for d in node.decorator_list], params=_params(node, in_cls),
                    body_hash=seg_hash(node), is_test=test_file,
                    is_public=not node.name.startswith("_") and (parent is None or parent.is_public or parent.kind == "module"),
                )
                symbols.append(s)
            elif isinstance(node, ast.ClassDef):
                qual = f"{parent.qualname}.{node.name}" if parent and parent.kind != "module" else node.name
                bases = [ast.unparse(b)[:60] for b in node.bases]
                fields_ = [{"name": st.target.id, "kind": "pos", "default": st.value is not None}
                           for st in node.body if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name)]
                non_def = [st for st in node.body if not isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
                s = Symbol(
                    id=f"{rel}::{qual}", file=rel, kind="class", name=node.name, qualname=qual,
                    parent=parent.id if parent and parent.kind != "module" else None,
                    lineno=start(node), end_lineno=node.end_lineno or node.lineno,
                    signature=f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}",
                    doc=_first_line(ast.get_docstring(node)),
                    refs=_collect(list(node.bases) + list(node.decorator_list) + [k.value for k in node.keywords] + non_def),
                    bases=bases, decorators=[ast.unparse(d)[:60] for d in node.decorator_list], params=fields_,
                    body_hash=seg_hash(node), is_test=test_file, is_public=not node.name.startswith("_"),
                )
                symbols.append(s)
                walk(node.body, s)
            elif (isinstance(node, ast.Assign) and parent is None and len(node.targets) == 1
                  and isinstance(node.targets[0], ast.Name) and isinstance(node.value, (ast.Name, ast.Attribute))):
                nm = node.targets[0].id
                ch = _chain(node.value)
                if ch and ch.split(".")[0] != nm:   # `x = x.attr` refers to itself: not an alias
                    symbols.append(Symbol(
                        id=f"{rel}::{nm}", file=rel, kind="alias", name=nm, qualname=nm, parent=None,
                        lineno=node.lineno, end_lineno=node.end_lineno or node.lineno, signature=f"{nm} = {ch}", doc="",
                        refs=[ch], body_hash=sha1(f"{nm}={ch}"), is_test=test_file, is_public=not nm.startswith("_")))
            elif isinstance(node, (ast.If, ast.Try, ast.With)) and parent is None:
                for blk in (node.body, getattr(node, "orelse", []), *[h.body for h in getattr(node, "handlers", [])]):
                    walk(blk, parent)

    # module symbol: imports + non-def top-level statements
    mod_id = f"{rel}::<module>"
    top_non_def = [n for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    main_guard = any(isinstance(n, ast.If) and "__name__" in ast.unparse(n.test) and "__main__" in ast.unparse(n.test)
                     for n in tree.body)
    module = Symbol(id=mod_id, file=rel, kind="module", name=rel.rsplit("/", 1)[-1], qualname="<module>", parent=None,
                    lineno=1, end_lineno=loc, signature=f"module {rel}", doc=_first_line(ast.get_docstring(tree)),
                    refs=_collect(top_non_def), body_hash=sha, is_test=test_file, is_public=True)
    symbols.append(module)
    walk(tree.body, None)
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                imports.append(ImportRec(rel, a.name, "", a.asname or a.name.split(".")[0], 0))
        elif isinstance(n, ast.ImportFrom):
            for a in n.names:
                imports.append(ImportRec(rel, n.module or "", a.name, a.asname or a.name, n.level))
    return FileIndex(rel, sha, loc, _merge_repeated(symbols, lines), imports, main_guard)
