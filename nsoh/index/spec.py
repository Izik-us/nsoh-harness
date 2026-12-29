"""Spec-vs-code drift detection: README claims checked symbolically against the index.

Checks: (1) quick-start snippet imports exist, (2) call keywords match real signatures,
(3) backticked identifiers in the README exist and are used by non-test code,
(4) extracts Frozen/Trainable table rows as machine-readable claims for contracts.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..utilities.pysafe import parse_python
from ..utilities.textio import read_text
from .graph import CodeGraph


@dataclass
class Finding:
    severity: str   # error | warn | info
    kind: str
    message: str


@dataclass
class SpecReport:
    findings: list = field(default_factory=list)
    claims: list = field(default_factory=list)

    def add(self, sev, kind, msg):
        self.findings.append(Finding(sev, kind, msg))


def _signature_params(index, sym, graph=None):
    """Parameters of a call target. A class's constructor is resolved through its bases; None when it cannot be."""
    if sym.kind == "class":
        init = next((m for m in index.children(sym.id) if m.name == "__init__"), None)
        if init is None and any("dataclass" in d for d in sym.decorators):   # generated __init__: own fields only
            return None if sym.bases else sym.params
        if init is None and graph is not None:
            iid = graph._method_in_mro(sym.id, "__init__")
            init = index.symbols.get(iid) if iid else None
        if init is not None:
            return init.params
        return None if sym.bases else sym.params   # inherited from something unresolvable: do not guess
    return sym.params


def _check_kwargs(rep, index, sym, call: ast.Call, where: str, graph=None):
    params = _signature_params(index, sym, graph)
    if params is None:
        return
    names = {p["name"] for p in params}
    if any(p["kind"] == "kwarg" for p in params):
        return
    for kw in call.keywords:
        if kw.arg and kw.arg not in names:
            rep.add("error", "snippet-kwarg", f"{where}: `{sym.qualname}(…{kw.arg}=…)` — no such parameter (has: {', '.join(sorted(names))[:120]})")
    npos = len(call.args)
    positional = [p for p in params if p["kind"] == "pos"]
    if npos > len(positional) and not any(p["kind"] == "vararg" for p in params):
        rep.add("error", "snippet-arity", f"{where}: `{sym.qualname}` takes {len(positional)} positional args, snippet passes {npos}")


def check_snippet(code: str, index, graph: CodeGraph, rep: SpecReport, label: str):
    try:
        tree = parse_python(code)
    except SyntaxError as e:
        rep.add("warn", "snippet-syntax", f"{label}: snippet does not parse ({e.msg})")
        return
    local: dict[str, object] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module:
            mod_file = graph.mod_file.get(n.module)
            if mod_file is None:
                continue  # external or unknown package
            for a in n.names:
                sid = graph._lookup_in_file(mod_file, a.name)
                if sid:
                    local[a.asname or a.name] = index.symbols[graph.deref(sid)]
                elif graph.mod_file.get(f"{n.module}.{a.name}") is None:
                    rep.add("error", "snippet-import", f"{label}: `from {n.module} import {a.name}` — name not exported by {mod_file}")
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        if isinstance(n.func, ast.Name) and n.func.id in local:
            _check_kwargs(rep, index, local[n.func.id], n, label, graph)
        elif isinstance(n.func, ast.Attribute):
            cands = [index.symbols[c] for c in graph.by_name.get(n.func.attr, [])
                     if index.symbols[c].kind == "method" and not index.symbols[c].is_test]
            if len(cands) == 1:
                _check_kwargs(rep, index, cands[0], n, label, graph)


_TICK = re.compile(r"`([A-Za-z_][A-Za-z0-9_\.]{3,})`")


def check_readme(index, graph: CodeGraph, readme: Path) -> SpecReport:
    rep = SpecReport()
    if not readme.exists():
        rep.add("info", "missing", f"{readme.name} not found")
        return rep
    md = read_text(readme)
    for i, m in enumerate(re.finditer(r"```(?:python|py)\n(.*?)```", md, re.S), 1):
        check_snippet(m.group(1), index, graph, rep, f"{readme.name} snippet #{i}")
    prod_reach = graph.reachable(graph.entry_points(False))
    seen = set()
    for name in _TICK.findall(md):
        base = name.split(".")[-1].rstrip("()")
        if base in seen or base.isupper() or not (any(c.isupper() for c in base[1:]) or "_" in base) or len(base) < 5:
            continue
        seen.add(base)
        hits = [index.symbols[graph.deref(s.id)] for s in index.symbols.values()
                if s.name == base and s.kind in ("class", "function", "alias") and not s.is_test]
        if not hits:
            continue_flag = base[0].isupper()
            if continue_flag:
                rep.add("warn", "readme-missing", f"README mentions `{base}` but no such class/function exists in the code")
        elif not any(h.id in prod_reach for h in hits):
            rep.add("warn", "readme-unwired", f"`{base}` exists ({hits[0].file}) but is not reachable from production entry points")
    for line in md.split("\n"):
        if line.strip().startswith("|") and re.search(r"\b(Frozen|Trainable)\b", line, re.I):
            cells = [c.strip(" *`") for c in line.strip().strip("|").split("|")]
            rep.claims.append(cells)
    return rep
