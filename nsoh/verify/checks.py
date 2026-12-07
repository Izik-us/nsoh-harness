"""Verifier stack, cheap -> expensive: syntax, scope, lint, graph (signature-break), tests, contracts."""
from __future__ import annotations

import fnmatch
import os
import json
import shutil
import sys
import shlex
import subprocess
from pathlib import Path

from ..adapters import detect_adapter
from ..index.symbols import index_source
from ..patching.edits import changed_line_count, diff_symbols
from ..util import run
from ..shell import run_shell
from .base import Verdict, Verifier
from .traceback import compress_output, failed_ids, pytest_passed_count


class SyntaxVerifier(Verifier):
    name, cost = "syntax", 0

    def run(self, ctx):
        errs = []
        for f in ctx.py_changed:
            fi = index_source(f, ctx.changes[f][1])
            if fi.error:
                errs.append(f"{f}: {fi.error}")
        return Verdict(self.name, not errs, summary="; ".join(errs) if errs else "all changed files parse")


class ScopeVerifier(Verifier):
    name, cost = "scope", 0

    def run(self, ctx):
        errs = []
        total = 0
        for f, (old, new) in ctx.changes.items():
            if ctx.allowed_files and f not in ctx.allowed_files and not (f.startswith("tests/") and old is None):
                errs.append(f"edited {f}, outside allowed files {sorted(ctx.allowed_files)[:6]}")
            if any(fnmatch.fnmatch(f, g) for g in ctx.constitution.protected_paths):
                errs.append(f"{f} is a protected path")
            total += changed_line_count(old, new)
            if f.endswith(".py") and old and new and not ctx.allow_removals:
                gone = [q for q in diff_symbols(f, old, new)["removed"]
                        if not q.split(".")[-1].startswith("_") and "." not in q]
                if gone:
                    errs.append(f"{f}: removed public symbol(s) {gone}")
        if total > ctx.cfg.max_changed_lines:
            errs.append(f"patch changes {total} lines (limit {ctx.cfg.max_changed_lines}); make it smaller")
        return Verdict(self.name, not errs, summary="; ".join(errs) if errs else f"{total} changed lines, in scope")




class AdapterDiagnosticsVerifier(Verifier):
    """Run language-adapter diagnostics on proposed source before accepting an edit."""
    name, cost = "adapter-diagnostics", 1

    def run(self, ctx):
        passed, failed, not_run = [], [], []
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
            else:
                detail = "; ".join(result.diagnostics) or result.output or "diagnostics failed"
                failed.append(f"{filename}: {detail}")

        if failed:
            return Verdict(self.name, False, summary="; ".join(failed[:6]),
                           detail="\\n".join(failed), raw="\\n".join(failed))
        if not passed and not_run:
            return Verdict(self.name, False, blocking=False, skipped=True, status="NOT RUN",
                           summary="; ".join(not_run[:6]))
        if not passed:
            return Verdict(self.name, False, blocking=False, skipped=True, status="SKIPPED",
                           summary="no changed files have adapter diagnostics")
        suffix = f"; not run: {'; '.join(not_run[:3])}" if not_run else ""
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
        hits = []
        for it in items:
            f = Path(it["filename"]).resolve().relative_to(ctx.root.resolve()).as_posix()
            ln = it["location"]["row"]
            if any(a <= ln <= b for a, b in ranges.get(f, [(0, 10**9)])):
                hits.append(f"{f}:{ln} {it['code']} {it['message']}")
        return Verdict(self.name, not hits, summary="; ".join(hits[:6]) if hits else "no new lint errors in changed lines")


def _breaking(old_params: list[dict], new_params: list[dict]) -> str | None:
    on, nn = [p["name"] for p in old_params], [p["name"] for p in new_params]
    if any(p["kind"] in ("kwarg", "vararg") for p in new_params):
        return None if set(on) <= set(nn) or any(p["kind"] == "kwarg" for p in new_params) else None
    removed = [n for n in on if n not in nn]
    if removed:
        return f"removed/renamed parameter(s) {removed}"
    new_required = [p["name"] for p in new_params if p["name"] not in on and not p["default"]]
    if new_required:
        return f"new required parameter(s) {new_required}"
    old_pos = [p["name"] for p in old_params if p["kind"] == "pos"]
    new_pos = [p["name"] for p in new_params if p["kind"] == "pos" and p["name"] in old_pos]
    if new_pos != old_pos:
        return "positional parameter order changed"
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
                sn = n.get(q)
                if sn is None or so.kind == "class":
                    continue
                why = _breaking(so.params, sn.params)
                if not why:
                    continue
                sid = f"{f}::{q}"
                callers = [c for c in g.callers(sid) if idx.symbols[c].file not in ctx.changes and idx.symbols[c].kind != "module"]
                if callers:
                    problems.append(f"{q}: {why}; callers not updated: {sorted(callers)[:4]}")
        return Verdict(self.name, not problems, summary="; ".join(problems) if problems else "no breaking signature changes")


def _known_failure_entry(entry) -> tuple[str, bool] | None:
    """Known failures are exact node IDs by default; globbing must be explicitly declared."""
    if isinstance(entry, str):
        value = entry.strip()
        return (value, False) if value else None
    if isinstance(entry, dict):
        value = str(entry.get("pattern") or entry.get("id") or "").strip()
        if not value:
            return None
        is_glob = entry.get("match") == "glob" or entry.get("glob") is True
        return value, is_glob
    return None


def _known_failure_matches(nodeid: str, entry) -> bool:
    parsed = _known_failure_entry(entry)
    if parsed is None:
        return False
    value, is_glob = parsed
    return fnmatch.fnmatchcase(nodeid, value) if is_glob else nodeid == value


def _collected_nodeids(output: str) -> list[str]:
    """Extract pytest node IDs from --collect-only -q output."""
    found = []
    for line in output.splitlines():
        value = line.strip()
        if "::" not in value or value.startswith(("=", "E ", "ERROR ")):
            continue
        # Quiet collection prints node IDs as one item per line. Discard summary
        # and progress text even when a plugin decorates the output.
        candidate = value.split()[0]
        if ".py::" in candidate and candidate not in found:
            found.append(candidate)
    return found


class TestVerifier(Verifier):
    name, cost = "tests", 2

    def _pytest(self, ctx, args):
        command_args = [sys.executable.replace("\\", "/"), "-m", "pytest", "-q", "--no-header",
                        "-p", "no:cacheprovider", "-rfE", *args]
        command = shlex.join(command_args)
        broker = getattr(ctx, "input_broker", None)
        result = run_shell(
            command, ctx.root, ctx.cfg.test_timeout,
            env={"PYTHONPATH": str(ctx.root), "PYTHONDONTWRITEBYTECODE": "1"},
            input_handler=(lambda prompt: broker.resolve(prompt, source="verification pytest")) if broker else None,
            isolate=False,
        )
        return result.rc, result.output

    def run(self, ctx):
        idx, g = ctx.index, ctx.graph
        touched = []
        for f in ctx.py_changed:
            old, new = ctx.changes[f]
            d = diff_symbols(f, old, new)
            touched += [f"{f}::{q}" for q in d["modified"] + d["removed"] if f"{f}::{q}" in idx.symbols]
            touched.append(f"{f}::<module>") if f"{f}::<module>" in idx.symbols else None
        files = [f for f in ctx.py_changed if f in idx.files and idx.symbols.get(f"{f}::<module>") and idx.symbols[f"{f}::<module>"].is_test]
        files += [f for f in g.tests_for(touched) if f not in files]
        files += [f for f in ctx.py_changed if f.startswith("tests/") and f not in files]
        files = sorted({f for f in files if (ctx.root / f).exists()})
        if not files:
            return Verdict(self.name, False, blocking=False, skipped=True, status="NOT RUN",
                           summary="no impacted tests found via call graph")

        entries = [entry for entry in (getattr(ctx.constitution, "known_failures", []) or [])
                   if _known_failure_entry(entry)]
        exact = [value for entry in entries
                 if (parsed := _known_failure_entry(entry)) is not None and not parsed[1]
                 for value in [parsed[0]]]
        patterns = [value for entry in entries
                    if (parsed := _known_failure_entry(entry)) is not None and parsed[1]
                    for value in [parsed[0]]]
        deselect = list(exact)
        if patterns:
            collect_rc, collected = self._pytest(ctx, ["--collect-only", "-q", *files])
            if collect_rc not in (0, 5):
                if collect_rc == 124:
                    return Verdict(self.name, False, summary="pytest timed out while collecting known-failure IDs",
                                   detail=compress_output(collected, 3600), raw=collected, status="ERROR")
                if collect_rc == 127 or "No module named pytest" in collected:
                    return Verdict(self.name, False, summary="pytest is unavailable; tests were not run",
                                   detail=compress_output(collected, 3600), raw=collected, status="NOT RUN")
                return Verdict(self.name, False, summary="pytest could not collect test IDs for explicit known-failure patterns",
                               detail=compress_output(collected, 3600), raw=collected, status="ERROR")
            nodeids = _collected_nodeids(collected)
            deselect.extend(nodeid for nodeid in nodeids
                            if any(fnmatch.fnmatchcase(nodeid, pattern) for pattern in patterns))
        deselect = list(dict.fromkeys(deselect))
        args = [f"--deselect={nodeid}" for nodeid in deselect] + files
        rc, out = self._pytest(ctx, args)
        passed = pytest_passed_count(out)
        if rc == 0:
            if passed < 1:
                return Verdict(self.name, False, blocking=True, skipped=True, status="SKIPPED",
                               summary="pytest exited successfully but no test passed; all selected tests may have been skipped or deselected",
                               detail=compress_output(out, 3600), raw=out)
            return Verdict(self.name, True, summary=f"{passed} test(s) passed across {len(files)} impacted file(s)", raw=out)
        if rc == 5:
            return Verdict(self.name, False, summary="no tests collected or every selected test was deselected",
                           detail=compress_output(out, 3600), raw=out, status="SKIPPED")
        if rc == 124:
            return Verdict(self.name, False, summary="pytest timed out", detail=compress_output(out, 3600),
                           raw=out, status="ERROR")
        if rc == 127 or "No module named pytest" in out:
            return Verdict(self.name, False, summary="pytest is unavailable; tests were not run",
                           detail=compress_output(out, 3600), raw=out, status="NOT RUN")
        ids = failed_ids(out)
        new = [nodeid for nodeid in ids
               if not any(_known_failure_matches(nodeid, entry) for entry in entries)]
        if ids and not new and passed > 0:
            return Verdict(self.name, True, summary=f"only known failures remained; {passed} other test(s) passed",
                           raw=out)
        if ids and not new and passed == 0:
            return Verdict(self.name, False, summary="known failures were the only failures, but no other test passed",
                           detail=compress_output(out, 3600), raw=out)
        return Verdict(self.name, False, summary=f"tests failed ({len(new or ids)}): {(new or ids)[:3]}",
                       detail=compress_output(out, 3600), raw=out)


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
            if cmd and cmd[0] == "python":
                cmd[0] = sys.executable
            cmd = [str(ctx.cfg.state_dir / t[len(".nsoh/"):]) if t.startswith(".nsoh/") else t for t in cmd]
            command = shlex.join([str(part).replace("\\", "/") for part in cmd])
            broker = getattr(ctx, "input_broker", None)
            execution = run_shell(
                command, ctx.root, c.get("timeout", ctx.cfg.contract_timeout),
                env={"PYTHONPATH": os.pathsep.join([str(ctx.root), nsoh_root]),
                     "NSOH_ROOT": str(ctx.root), "PYTHONDONTWRITEBYTECODE": "1"},
                input_handler=(lambda prompt: broker.resolve(prompt, source=f"contract {c['name']}")) if broker else None,
                isolate=False,
            )
            rc, out = execution.rc, execution.output
            if rc == 77:
                res.append(f"{c['name']}: skipped")
                if c.get("blocking", True):
                    required_skips.append(c["name"])
            elif rc != 0:
                status = "ERROR" if rc == 124 else "NOT RUN" if rc == 127 else "FAILED"
                failed.append((c, compress_output(out, 2000), out, status))
                res.append(f"{c['name']}: {status}")
            else:
                res.append(f"{c['name']}: ok")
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


def default_verifiers() -> list[Verifier]:
    return [SyntaxVerifier(), ScopeVerifier(), AdapterDiagnosticsVerifier(), LintVerifier(), GraphVerifier(), TestVerifier(), ContractVerifier()]
