"""Verifier stack, cheap -> expensive: syntax, scope, lint, graph (signature-break), tests, contracts."""
from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from ..adapters import detect_adapter
from ..index.symbols import index_source, is_test_file
from ..patching.edits import changed_line_count, diff_symbols
from ..utilities.rejections import key_reason
from ..utilities.shell import run_shell
from ..utilities.util import run
from .base import Verdict, Verifier
from .traceback import compress_output, failed_ids


def _source_excerpt(src: str, line: int, radius: int = 2) -> str:
    """The reported line with a little context, so a small model can see what it actually wrote."""
    lines = src.split("\n")
    lo, hi = max(1, line - radius), min(len(lines), line + radius)
    return "\n".join(f"{'>' if i == line else ' '} {i:>4} | {lines[i - 1][:160]}" for i in range(lo, hi + 1))


class SyntaxVerifier(Verifier):
    name, cost = "syntax", 0

    def run(self, ctx):
        errs, details = [], []
        for f in ctx.py_changed:
            fi = index_source(f, ctx.changes[f][1])
            if fi.error:
                errs.append(f"{f}: {fi.error}")
                m = re.search(r"line (\d+)", fi.error)
                if m:
                    details.append(f"{f}\n{_source_excerpt(ctx.changes[f][1], int(m.group(1)))}")
        ctx.cache.setdefault("examined", set()).update(ctx.py_changed)
        return Verdict(self.name, not errs, summary="; ".join(errs) if errs else "all changed files parse",
                       detail="\n".join(details))


def _is_new_test_module(f: str) -> bool:
    """A new pytest module under tests/ (test_*.py / *_test.py). Shared fixtures and pytest configuration are not."""
    name = f.rsplit("/", 1)[-1]
    return f.startswith("tests/") and name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _test_edit_allowed(ctx, f: str) -> bool:
    allowance = getattr(ctx, "allow_test_edits", False)
    return allowance is True or (not isinstance(allowance, bool) and f in allowance)


def _removed_public(f: str, old: str, new: str | None) -> list[str]:
    """Public symbols (functions, classes and public methods) present in `old` but not in `new`. A deleted or emptied
    file removes every public symbol it had."""
    if new and index_source(f, new).error:
        return []                       # the syntax verifier reports this; do not double-report every symbol
    return [q for q in diff_symbols(f, old, new or "")["removed"] if not any(p.startswith("_") for p in q.split("."))]


class ScopeVerifier(Verifier):
    name, cost = "scope", 0

    def run(self, ctx):
        errs = []
        total = 0
        examined = ctx.cache.setdefault("examined", set())
        for f, (old, new) in ctx.changes.items():
            if f.endswith((".pyc", ".pyo")) or "__pycache__/" in f:
                errs.append(f"{f}: compiled bytecode must not be part of a patch")
            if ctx.allowed_files and f not in ctx.allowed_files and not (_is_new_test_module(f) and old is None):
                errs.append(f"edited {f}, outside allowed files {sorted(ctx.allowed_files)[:6]}")
            if old is not None and is_test_file(f) and not _test_edit_allowed(ctx, f):
                errs.append(f"modified existing test file {f}; changing tests needs an explicit allowance "
                            "(name the file in the task, or set allow_test_edits in the constitution)")
            if any(fnmatch.fnmatch(f, g) for g in ctx.constitution.protected_paths):
                errs.append(f"{f} is a protected path")
            total += changed_line_count(old, new)
            if f.endswith(".py") and old:
                if new is None or not new.strip():
                    examined.add(f)             # a deleted/emptied module is examined here: its symbols are gone
                if not ctx.allow_removals:
                    gone = _removed_public(f, old, new)
                    if gone:
                        how = " (file deleted)" if new is None else " (file emptied)" if not new.strip() else ""
                        errs.append(f"{f}: removed public symbol(s) {gone[:8]}{how}")
            elif f.endswith(".py") and new is None:
                examined.add(f)
        if total > ctx.cfg.max_changed_lines:
            errs.append(f"patch changes {total} lines (limit {ctx.cfg.max_changed_lines}); make it smaller")
        return Verdict(self.name, not errs, summary="; ".join(errs) if errs else f"{total} changed lines, in scope")


class AdapterDiagnosticsVerifier(Verifier):
    """Run language-adapter diagnostics on proposed source before accepting an edit."""
    name, cost = "adapter-diagnostics", 1

    def run(self, ctx):
        passed, failed, not_run = [], [], []
        advisory, best_effort = [], []     # failures/passes without project configuration: never blocking
        for filename, (_, proposed) in ctx.changes.items():
            if proposed is None or filename.endswith(".py"):
                continue
            adapter = detect_adapter(filename)
            if adapter is None:
                continue
            if not adapter.capabilities().get("diagnostics", False):
                not_run.append(f"{filename}: {adapter.language} diagnostics unavailable")
                continue
            result = adapter.diagnostics(ctx.root / filename, proposed)
            if result.unsupported:
                not_run.append(f"{filename}: {'; '.join(result.diagnostics) or 'diagnostics unsupported'}")
            elif result.ok:
                passed.append(filename)
                if getattr(result, "best_effort", False):
                    best_effort.append(filename)
            elif getattr(result, "best_effort", False):
                detail = "; ".join(result.diagnostics) or result.output or "diagnostics failed"
                advisory.append(f"{filename}: {detail}")
            else:
                detail = "; ".join(result.diagnostics) or result.output or "diagnostics failed"
                failed.append(f"{filename}: {detail}")

        if advisory and not failed:
            return Verdict(self.name, False, blocking=False,
                           summary="best-effort check (no compile database/tsconfig), not blocking: "
                                   + "; ".join(advisory[:6]),
                           detail="\n".join(advisory), raw="\n".join(advisory))
        if failed:
            return Verdict(self.name, False, summary="; ".join(failed[:6]),
                           detail="\n".join(failed), raw="\n".join(failed))
        if not passed and not_run:
            return Verdict(self.name, False, blocking=False, skipped=True, status="NOT RUN",
                           summary="; ".join(not_run[:6]))
        if not passed:
            return Verdict(self.name, False, blocking=False, skipped=True, status="SKIPPED",
                           summary="no changed files have adapter diagnostics")
        ctx.cache.setdefault("examined", set()).update(passed)
        suffix = f"; not run: {'; '.join(not_run[:3])}" if not_run else ""
        if best_effort:
            suffix += f" (best-effort, no project configuration: {', '.join(best_effort[:3])})"
        return Verdict(self.name, True,
                       summary=f"adapter diagnostics passed for {len(passed)} file(s){suffix}")


class LintVerifier(Verifier):
    name, cost = "lint", 1

    def run(self, ctx):
        if not ctx.py_changed:
            return Verdict(self.name, False, blocking=False, skipped=True, status="SKIPPED",
                           summary="no python changes")
        if shutil.which("ruff") is None:
            return Verdict(self.name, False, blocking=False, skipped=True, status="NOT RUN",
                           summary="ruff is not installed")
        ranges = ctx.sandbox.changed_ranges()
        rc, out = run(["ruff", "check", "--select", "E9,F63,F7,F82,F811,F841", "--output-format", "json", "--no-cache", *ctx.py_changed], ctx.root, 120)
        if rc == 124:
            return Verdict(self.name, False, summary="ruff timed out", detail=out, raw=out, status="ERROR")
        if rc == 127:
            return Verdict(self.name, False, blocking=False, summary="ruff could not be started", detail=out,
                           raw=out, status="NOT RUN")
        if rc not in (0, 1):
            return Verdict(self.name, False, summary=f"ruff exited with status {rc}", detail=out, raw=out, status="ERROR")
        try:
            items = json.loads(out)
        except Exception:
            return Verdict(self.name, False, summary="ruff output unreadable", detail=out, raw=out, status="ERROR")
        hits, warnings = [], []
        for it in items:
            f = Path(it["filename"]).resolve().relative_to(ctx.root.resolve()).as_posix()
            ln = it["location"]["row"]
            if any(a <= ln <= b for a, b in ranges.get(f, [(0, 10**9)])):
                src = (ctx.root / f).read_text(encoding="utf-8", errors="replace").split("\n")
                text = f"{f}:{ln} {it['code']} {it['message']} | line {ln} is: {src[ln - 1].strip()[:100]}"
                if it["code"] == "F841":          # an unused variable does not break anything: report, do not reject
                    warnings.append(text)
                else:
                    hits.append(text + (_nested_hint(src, it["message"]) if it["code"] == "F821" else ""))
        summary = "; ".join(hits[:6]) if hits else "no new lint errors in changed lines"
        if warnings:
            summary += "; warning only: " + "; ".join(warnings[:3])
        return Verdict(self.name, not hits, summary=summary)


def _nested_hint(src: list[str], message: str) -> str:
    """For an undefined name that IS defined, only inside some function: say where, so the model can move it."""
    m = re.search(r"`(\w+)`", message)
    if not m:
        return ""
    try:
        tree = ast.parse("\n".join(src))
    except SyntaxError:
        return ""
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if isinstance(node, ast.ClassDef) and node.name == m.group(1):
                    return (f" ({node.name} is defined inside {fn.name}() at line {node.lineno}, so other functions "
                            "cannot see it: move that class to the top level of the file)")
    return ""


def _shape(params: list[dict]):
    pos = [p for p in params if p["kind"] == "pos"]
    kwonly = [p for p in params if p["kind"] == "kwonly"]
    return pos, kwonly, any(p["kind"] == "vararg" for p in params), any(p["kind"] == "kwarg" for p in params)


def _bind(params: list[dict], npos: int, kws) -> str | None:
    """Why a call with `npos` positional arguments and keyword names `kws` does not bind to `params` (None: it binds)."""
    pos, kwonly, var, varkw = _shape(params)
    if npos > len(pos) and not var:
        return f"takes at most {len(pos)} positional argument(s), a call passes {npos}"
    filled = {p["name"] for p in pos[:npos]}
    names = {p["name"] for p in pos + kwonly}
    for k in sorted(kws):
        if k in filled:
            return f"parameter {k!r} would receive two values"
        if k not in names and not varkw:
            return f"does not accept keyword {k!r}"
    missing = [p["name"] for p in pos[npos:] + kwonly if not p["default"] and p["name"] not in kws]
    if missing:
        return f"new required parameter(s) {missing}"
    return None


def _breaking(old_params: list[dict], new_params: list[dict]) -> str | None:
    """Every call shape that bound to the old signature must still bind, to the same parameters, under the new one:
    each previously valid positional count and each previously accepted keyword. Variadics take part in the
    comparison instead of short-circuiting it."""
    opos, okw, ovar, ovarkw = _shape(old_params)
    npos, nkw, nvar, nvarkw = _shape(new_params)
    new_names = {p["name"] for p in npos + nkw}
    removed = [p["name"] for p in opos + okw if p["name"] not in new_names]
    if removed and not nvarkw:
        return f"removed/renamed parameter(s) {removed}"
    if ovarkw and not nvarkw:
        return "no longer accepts arbitrary keyword arguments (**kwargs removed)"
    if ovar and not nvar:
        return "no longer accepts extra positional arguments (*args removed)"
    for i, p in enumerate(opos):
        if i >= len(npos) or npos[i]["name"] != p["name"]:
            return f"positional parameter order changed at position {i + 1} ({p['name']!r})"
    if ovar and len(npos) > len(opos):
        return f"positional arguments that went to *args now bind to {[p['name'] for p in npos[len(opos):]]}"
    first = next((i for i, p in enumerate(opos) if p["default"]), len(opos))
    required_kw = {p["name"] for p in opos[first:] + okw if not p["default"]}
    for n in range(first, len(opos) + 1 + (1 if ovar else 0)):
        base = required_kw - {p["name"] for p in opos[:n]}
        optional = [p["name"] for p in opos[n:] + okw if p["default"]]
        for kws in [base] + [base | {k} for k in optional]:
            why = _bind(new_params, n, kws)
            if why:
                return why
    return None


def _call_shapes(src: str, caller_qualname: str, callee_name: str) -> list[tuple[int, set, bool]] | None:
    """(positional count, keyword names, uses */** unpacking) for each call to `callee_name` inside the caller.
    None when the caller no longer exists in `src`."""
    import ast
    try:
        from ..utilities.pysafe import parse_python
        tree = parse_python(src)
    except SyntaxError:
        return None
    node, body = None, tree.body
    for part in caller_qualname.split("."):
        node = next((x for x in body if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                     and x.name == part), None)
        if node is None:
            return None
        body = node.body
    out = []
    for c in ast.walk(node):
        if not isinstance(c, ast.Call):
            continue
        fn = c.func
        name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
        if name != callee_name:
            continue
        star = any(isinstance(x, ast.Starred) for x in c.args) or any(k.arg is None for k in c.keywords)
        out.append((len(c.args), {k.arg for k in c.keywords if k.arg}, star))
    return out


def _signature_params(syms: dict, q: str):
    """Callable parameters of symbol `q`: functions/methods directly; classes through their own __init__ (or their
    dataclass fields). None when the class's constructor cannot be determined from this file."""
    s = syms[q]
    if s.kind != "class":
        return s.params
    init = syms.get(f"{q}.__init__")
    if init is not None:
        return init.params
    if any(d.split("(")[0].endswith("dataclass") for d in s.decorators):
        return s.params
    return None


class GraphVerifier(Verifier):
    """Symbolic guard: a signature change must not strand callers that were not updated."""
    name, cost = "graph", 1

    def run(self, ctx):
        problems = []
        idx, g = ctx.index, ctx.graph
        for f in ctx.py_changed:
            old, new = ctx.changes[f]
            if old is None:
                continue
            o = {s.qualname: s for s in index_source(f, old).symbols if s.kind in ("function", "method", "class")}
            n = {s.qualname: s for s in index_source(f, new).symbols if s.kind in ("function", "method", "class")}
            for q, so in o.items():
                if q not in n or (so.kind == "class") != (n[q].kind == "class"):
                    continue
                op, np_ = _signature_params(o, q), _signature_params(n, q)
                if op is None or np_ is None:
                    continue
                why = _breaking(op, np_)
                if not why:
                    continue
                sid = f"{f}::{q}"
                stranded = []
                for c in sorted(g.callers(sid)):
                    cs = idx.symbols.get(c)
                    if cs is None or cs.kind == "module":
                        continue
                    if cs.file not in ctx.changes:
                        stranded.append(c)            # caller not touched by the patch: still uses the old shape
                        continue
                    src = ctx.changes[cs.file][1]
                    if src is None:
                        continue                      # caller's file was deleted (the scope check covers that)
                    shapes = _call_shapes(src, cs.qualname, so.name)
                    if not shapes:
                        continue                      # caller removed, or no longer calls this symbol
                    bad = [w for npos_, kws, star in shapes if not star and (w := _bind(np_, npos_, kws))]
                    if bad:
                        stranded.append(f"{c} ({bad[0]})")
                if stranded:
                    problems.append(f"{q}: {why}; callers not updated: {stranded[:4]}")
        return Verdict(self.name, not problems, summary="; ".join(problems) if problems else "no breaking signature changes")


MAX_TEST_FILES = 6


_SUMMARY_RE = re.compile(r"^=*\s*(no tests ran|\d+ \w+(?:, \d+ \w+)*) in \d+(?:\.\d+)?s\b", re.M)


def passed_count(out: str) -> int | None:
    """Number of tests pytest's final summary line reports as passed; None when there is no summary line (for example
    when the output was cut before it), so the caller cannot tell."""
    lines = _SUMMARY_RE.findall(out)
    if not lines:
        return None
    hit = re.search(r"\b(\d+) passed\b", lines[-1])
    return int(hit.group(1)) if hit else 0


def known_failure_rules(entries) -> tuple[list[str], list[str]]:
    """Split constitution known failures into exact node ids and glob patterns. Ids match exactly by default; an entry
    is a glob only when explicitly marked with the `glob:` prefix."""
    exact, globs = [], []
    for e in entries or []:
        if not isinstance(e, str) or not e.strip():
            continue
        (globs.append(e[5:].strip()) if e.startswith("glob:") else exact.append(e.strip()))
    return exact, globs


class TestVerifier(Verifier):
    name, cost = "tests", 2

    def _pytest(self, ctx, args):
        command_args = [sys.executable.replace("\\", "/"), "-m", "pytest", "-q", "--no-header",
                        "-p", "no:cacheprovider", "-rfE", *args]
        command = shlex.join(command_args)
        broker = getattr(ctx, "input_broker", None)
        broker_resolve = broker.resolve if broker is not None else None
        assert broker_resolve is not None or broker is None
        result = run_shell(
            command, ctx.root, ctx.cfg.test_timeout,
            env={"PYTHONPATH": os.pathsep.join([str(ctx.root), *_source_root_paths(ctx)]), "PYTHONDONTWRITEBYTECODE": "1"},
            input_handler=(lambda prompt: broker.resolve(prompt, source="verification pytest")) if broker else None,
            isolate=False,
        )
        return result.rc, result.output

    def run(self, ctx):
        idx, g = ctx.index, ctx.graph
        touched = []
        for f, (old, new) in ctx.changes.items():
            if not f.endswith(".py"):
                continue
            d = diff_symbols(f, old, new)
            touched += [f"{f}::{q}" for q in d["modified"] + d["removed"] if f"{f}::{q}" in idx.symbols]
            touched.append(f"{f}::<module>") if f"{f}::<module>" in idx.symbols else None
            if new is None or not new.strip():      # deleted/emptied module: everything that imported it is impacted
                touched += [sid for sid, sym in idx.symbols.items() if sym.file == f and sid not in touched]
        files = [f for f in ctx.py_changed if f in idx.files and idx.symbols.get(f"{f}::<module>") and idx.symbols[f"{f}::<module>"].is_test]
        files += [f for f in g.tests_for(touched) if f not in files]
        files += [f for f in ctx.py_changed if f.startswith("tests/") and f not in files]
        files = [f for f in files if (ctx.root / f).exists()]
        dropped = len(files) - MAX_TEST_FILES
        files = files[:MAX_TEST_FILES]
        capped = f"; {dropped} more impacted test file(s) not run (cap {MAX_TEST_FILES})" if dropped > 0 else ""
        if not files:
            return Verdict(self.name, False, blocking=False, skipped=True, status="NOT RUN",
                           summary="no impacted tests found via call graph")
        exact, globs = known_failure_rules(ctx.constitution.known_failures)
        deselect = [x for i in exact for x in ("--deselect", i)]
        rc, out = self._pytest(ctx, [*deselect, *files])
        passed = passed_count(out)
        if rc == 0:
            if passed == 0:                     # a summary exists and nothing passed: all skipped/deselected
                return Verdict(self.name, False, blocking=False, status="SKIPPED", raw=out,
                               summary=f"no impacted test passed (all skipped or deselected) in {len(files)} file(s){capped}")
            return Verdict(self.name, True, summary=f"{len(files)} impacted test file(s) passed{f' ({passed} tests)' if passed else ''}{capped}", raw=out)
        if rc == 5:
            if exact and "deselected" in out:
                return Verdict(self.name, False, blocking=False, status="SKIPPED", raw=out,
                               summary="only known failures were selected; they were deselected, so no test ran")
            return Verdict(self.name, False, summary="no tests collected", detail=compress_output(out, 3600),
                           raw=out, status="SKIPPED")
        if rc == 124:
            return Verdict(self.name, False, summary="pytest timed out", detail=compress_output(out, 3600),
                           raw=out, status="ERROR")
        if rc == 127 or "No module named pytest" in out:
            return Verdict(self.name, False, summary="pytest is unavailable; tests were not run",
                           detail=compress_output(out, 3600), raw=out, status="NOT RUN")
        ids = failed_ids(out)
        new = [i for i in ids if i not in exact and not any(fnmatch.fnmatchcase(i, p) for p in globs)]
        if ids and not new and (passed or 0) > 0:
            return Verdict(self.name, True, summary=f"only known failures: {ids[:3]}; {passed} other test(s) passed{capped}", raw=out)
        return Verdict(self.name, False, summary=f"tests failed ({len(new or ids)}): {(new or ids)[:3]}{capped}", detail=compress_output(out, 3600), raw=out)


class ContractVerifier(Verifier):
    """Runs project-defined contract scripts (shape dry-runs, param-group accounting...). Exit 77 = skip."""
    name, cost = "contracts", 3

    def run(self, ctx):
        res, failed, required_skips = [], [], []
        nsoh_root = str(Path(__file__).resolve().parents[2])
        for c in ctx.constitution.contracts:
            pats = c.get("applies_to") or []
            if pats and not any(fnmatch.fnmatch(f, p) for f in ctx.changes for p in pats):
                continue
            cmd = c["cmd"] if isinstance(c["cmd"], list) else c["cmd"].split()
            cmd = list(cmd)                       # never rewrite the constitution's own list in place
            if cmd and cmd[0] == "python":
                cmd[0] = sys.executable
            cmd = [str(ctx.cfg.state_dir / t[len(".nsoh/"):]) if t.startswith(".nsoh/") else t for t in cmd]
            command = shlex.join([str(part).replace("\\", "/") for part in cmd])
            broker = getattr(ctx, "input_broker", None)
            broker_resolve = broker.resolve if broker is not None else None
            execution = run_shell(
                command, ctx.root, c.get("timeout", ctx.cfg.contract_timeout),
                env={"PYTHONPATH": os.pathsep.join([str(ctx.root), *_source_root_paths(ctx), nsoh_root]),
                     "NSOH_ROOT": str(ctx.root), "PYTHONDONTWRITEBYTECODE": "1"},
                input_handler=(lambda prompt: broker_resolve(prompt, source=f"contract {c['name']}")) if broker_resolve is not None else None,
                isolate=False,
            )
            rc, out = execution.rc, execution.output
            if rc == 77:
                res.append(f"{c['name']}: skipped")
                if c.get("blocking", True):
                    required_skips.append(c["name"])
            elif rc != 0:
                status = "ERROR" if rc == 124 else "NOT RUN" if rc == 127 else "FAILED"
                head = f"contract {c['name']} {status}: {key_reason(out)}" + (f"\nwhat to do: {c['hint']}" if c.get("hint") else "")
                failed.append((c, head + "\n" + compress_output(out, 2000), out, status))
                res.append(f"{c['name']}: {status}")
            else:
                res.append(f"{c['name']}: ok")
                if pats:      # a passing contract scoped to these files counts as having examined them
                    ctx.cache.setdefault("examined", set()).update(
                        f for f in ctx.changes if any(fnmatch.fnmatch(f, p) for p in pats))
        if not res:
            return Verdict(self.name, False, blocking=False, skipped=True, status="SKIPPED",
                           summary="no applicable contracts")
        blocking = any(c.get("blocking", True) for c, *_ in failed) or bool(required_skips)
        if required_skips:
            return Verdict(self.name, False, blocking=True, skipped=True, status="NOT RUN",
                           summary="; ".join(res) + f"; mandatory contract(s) skipped: {required_skips}",
                           detail="\n".join(d for _, d, _, _ in failed),
                           raw="\n".join(r for *_, r, _ in failed))
        if failed:
            status = "ERROR" if any(item[3] == "ERROR" for item in failed) else \
                "NOT RUN" if any(item[3] == "NOT RUN" for item in failed) else "FAILED"
            return Verdict(self.name, False, blocking=blocking, status=status, summary="; ".join(res),
                           detail="\n".join(d for _, d, _, _ in failed),
                           raw="\n".join(r for *_, r, _ in failed))
        if all(r.endswith(": skipped") for r in res):
            return Verdict(self.name, False, blocking=False, skipped=True, status="SKIPPED", summary="; ".join(res))
        return Verdict(self.name, True, summary="; ".join(res))


class CoverageVerifier(Verifier):
    """Runs last: every changed file must have been examined by some verifier (Python files by the syntax/scope
    checks, other languages by adapter diagnostics, any file by a passing contract whose `applies_to` names it).
    A file nothing examined gets a blocking NOT RUN verdict, unless it matches the constitution's `unverified_ok`
    globs (documentation by default)."""
    name, cost = "coverage", 99

    def run(self, ctx):
        examined = ctx.cache.get("examined", set())
        ok_globs = getattr(ctx.constitution, "unverified_ok", None) or []
        missed = [f for f in ctx.changes
                  if f not in examined and not any(fnmatch.fnmatch(f, g) for g in ok_globs)]
        if missed:
            return Verdict(self.name, False, status="NOT RUN",
                           summary=f"no verifier examined {missed[:6]}" + (f" (+{len(missed) - 6} more)" if len(missed) > 6 else "")
                           + "; add a contract with applies_to for them, or list them in unverified_ok")
        return Verdict(self.name, True, summary=f"all {len(ctx.changes)} changed file(s) examined")


def default_verifiers() -> list[Verifier]:
    return [SyntaxVerifier(), ScopeVerifier(), AdapterDiagnosticsVerifier(), LintVerifier(), GraphVerifier(), TestVerifier(),
            ContractVerifier(), CoverageVerifier()]


def _source_root_paths(ctx) -> list[str]:
    """Detected source roots (e.g. `src/`) put on the module search path for tests and contracts."""
    graph = getattr(ctx, "graph", None)
    return [str(ctx.root / r) for r in (getattr(graph, "source_roots", None) or [])]
