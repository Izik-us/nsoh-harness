"""Verifier stack, cheap -> expensive: syntax, scope, lint, graph (signature-break), tests, contracts."""
from __future__ import annotations

import ast
import fnmatch
import inspect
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
    name, cost = "scope", 1

    @staticmethod
    def _test_or_config(path: str) -> bool:
        from pathlib import PurePosixPath
        p = PurePosixPath(path.replace("\\", "/"))
        return p.parts[:1] in {("tests",), ("test",)} or p.name.startswith("test_") or p.name in {
            "conftest.py", "pytest.ini", "tox.ini", "noxfile.py"
        }

    def run(self, ctx):
        issues, changed = [], 0
        files = sorted(ctx.changes)
        if len(files) > getattr(ctx.cfg, "max_changed_files", 40):
            issues.append(f"too many changed files ({len(files)})")
        for path, (old, new) in ctx.changes.items():
            from pathlib import PurePosixPath
            p = PurePosixPath(path.replace("\\", "/"))
            if p.suffix.casefold() == ".pyc" or "__pycache__" in p.parts:
                issues.append(f"{path}: compiled bytecode is not an editable source file")
                continue
            existed = old is not None
            new_test = self._test_or_config(path) and not existed and p.name not in {
                "conftest.py", "pytest.ini", "tox.ini", "noxfile.py"
            }
            if self._test_or_config(path) and existed and not getattr(ctx, "allow_test_edits", False):
                issues.append(f"{path}: editing an existing test/configuration file requires explicit test-edit allowance")
            elif path not in ctx.allowed_files and not new_test:
                issues.append(f"{path}: outside authorised edit scope")
            for protected in getattr(ctx.constitution, "protected_paths", []) or []:
                if fnmatch.fnmatch(path, protected):
                    issues.append(f"{path}: protected path")
                    break
            changed += changed_line_count(old, new)
            if existed and path.casefold().endswith(".py"):
                old_symbols = index_source(path, old or "").symbols
                new_symbols = index_source(path, new or "").symbols
                remaining = {sym.qualname for sym in new_symbols}
                removed = [sym.qualname for sym in old_symbols
                           if sym.qualname not in remaining
                           and sym.kind in {"function", "class", "method"}
                           and all(part and not part.startswith("_") for part in sym.qualname.split("."))]
                if removed and not getattr(ctx, "allow_removals", False):
                    issues.append(f"{path}: removed public symbol(s): {removed[:8]}")
        max_lines = getattr(ctx.cfg, "max_changed_lines", 500)
        if changed > max_lines:
            issues.append(f"too many changed lines ({changed} > {max_lines})")
        return Verdict(self.name, not issues,
                       summary="; ".join(issues[:12]) if issues else f"scope clear: {len(files)} file(s), {changed} changed line(s)")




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


def _call_signature_issues(source: str, names: set[str], signature: inspect.Signature, path: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"{path}: cannot inspect callers: {exc.msg}"]
    issues = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""
        if called not in names:
            continue
        if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
            issues.append(f"{path}:{node.lineno}: dynamic call arguments cannot be proven compatible")
            continue
        try:
            signature.bind(*[object() for _ in node.args],
                           **{k.arg: object() for k in node.keywords if k.arg is not None})
        except TypeError as exc:
            issues.append(f"{path}:{node.lineno}: call no longer binds: {exc}")
    return issues


class GraphVerifier(Verifier):
    name, cost = "graph", 2

    @staticmethod
    def _init(symbols, cls):
        q = cls.qualname + ".__init__"
        return next((s for s in symbols if s.qualname == q and s.kind in {"method", "function"}), None)

    def run(self, ctx):
        issues = []
        for path in ctx.py_changed:
            old, new = ctx.changes.get(path, (None, None))
            before = index_source(path, old or "").symbols
            after = index_source(path, new or "").symbols
            new_by_q = {s.qualname: s for s in after}
            for old_symbol in before:
                if old_symbol.kind not in {"function", "method", "class"}:
                    continue
                current = new_by_q.get(old_symbol.qualname)
                if current is None:
                    continue
                if old_symbol.kind == "class":
                    old_init, new_init = self._init(before, old_symbol), self._init(after, current)
                    old_params = old_init.params if old_init else []
                    new_params = new_init.params if new_init else []
                    if not _breaking(old_params, new_params):
                        continue
                    signature = _signature(new_params)
                    names = {old_symbol.name}
                else:
                    if not _breaking(old_symbol.params, current.params):
                        continue
                    signature = _signature(current.params)
                    names = {old_symbol.name, old_symbol.qualname.split(".")[-1]}
                sid = f"{path}::{old_symbol.qualname}"
                try:
                    callers = set(ctx.graph.callers(sid))
                except Exception:
                    callers = set()
                files = {path}
                for caller_id in callers:
                    caller = getattr(ctx.index, "symbols", {}).get(caller_id)
                    if caller is not None:
                        files.add(caller.file)
                for caller_path in sorted(f for f in files if f and f.endswith(".py")):
                    if caller_path in ctx.changes:
                        source = ctx.changes[caller_path][1] or ""
                    else:
                        try:
                            source = (ctx.root / caller_path).read_text(encoding="utf-8")
                        except (OSError, UnicodeError):
                            issues.append(f"{caller_path}: caller source unavailable for {old_symbol.qualname}")
                            continue
                    issues.extend(_call_signature_issues(source, names, signature, caller_path))
        return Verdict(self.name, not issues,
                       summary="; ".join(issues[:10]) if issues else "changed signatures and callers are compatible")




class CoverageVerifier(Verifier):
    name, cost = "coverage", 4
    TEXT_FORMATS = {".md", ".rst", ".txt", ".json", ".jsonl", ".toml", ".yaml", ".yml",
                    ".ini", ".cfg", ".csv", ".tsv", ".sh", ".ps1", ".bat", ".patch", ".diff"}
    SPECIAL_NAMES = {".gitignore", ".gitattributes", ".editorconfig", "license", "makefile"}

    def run(self, ctx):
        unknown = []
        for path in sorted(ctx.changes):
            from pathlib import PurePosixPath
            p = PurePosixPath(path.replace("\\", "/"))
            if p.suffix.casefold() in {".py", ".pyc"} or "__pycache__" in p.parts:
                continue
            if p.suffix.casefold() in self.TEXT_FORMATS or p.name.casefold() in self.SPECIAL_NAMES:
                continue
            try:
                from ..adapters.polyglot import detect_adapter
                adapter = detect_adapter(path)
            except Exception:
                adapter = None
            if adapter is None:
                unknown.append(path)
        if unknown:
            return Verdict(self.name, False, blocking=True, skipped=True, status="NOT RUN",
                           summary=f"no verifier examined changed file(s): {unknown[:8]}")
        return Verdict(self.name, True, summary=f"verification coverage recognised all {len(ctx.changes)} changed file(s)")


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
