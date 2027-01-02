"""Built-in tools: structural navigation, retrieval, execution, verified editing, memory."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, cast

from ..core.apcm import shown_source_lines
from ..core.input_broker import InputBroker, run_interactive_python
from ..index.repomap import render_repo_map
from ..index.spec import check_readme
from ..index.store import SKIP_DIRS
from ..patching.edits import Edit
from ..utilities.cmdhints import command_hint
from ..utilities.isolation import capability
from ..utilities.permissions import is_readonly
from ..utilities.rejections import gone_note
from ..utilities.sensitive import is_sensitive_path
from ..utilities.shell import run_shell
from ..utilities.textio import read_file as read_tf
from ..utilities.textio import read_text
from ..utilities.util import run
from ..verify.checks import passed_count
from ..verify.traceback import compress_output
from ..web.tools import WEB_TOOLS
from .registry import Registry, Tool, ToolContext, ToolResult, recall_page_chars
from .registry import page_bounds as _page_bounds

TEXT_EXT = (".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".c", ".h", ".cpp", ".cc", ".cxx", ".c++", ".hpp", ".hh", ".hxx", ".h++", ".m", ".lua", ".rs", ".go", ".java", ".cs", ".kt", ".kts", ".swift", ".rb", ".php", ".r", ".jl", ".sql", ".sh", ".bash", ".zsh", ".ex", ".exs", ".hs", ".ml", ".mli", ".scala", ".sc", ".dart", ".zig", ".html", ".htm", ".css", ".scss", ".md", ".mdx", ".markdown", ".rst", ".tex", ".toml", ".json", ".jsonc", ".yml", ".yaml", ".xml", ".ini", ".cfg", ".properties", ".csv", ".tsv", ".proto", ".graphql", ".gql", ".hcl", ".tf", ".nix", ".vue", ".svelte", ".dockerfile", ".mk", ".cmake", ".txt", ".f", ".for", ".f90", ".f95", ".f03", ".f08", ".v", ".vh", ".sv", ".svh", ".vhd", ".vhdl", ".asm", ".s", ".pm", ".clj", ".cljs", ".cljc", ".edn", ".erl", ".hrl", ".fs", ".fsi", ".fsx", ".ps1", ".psm1", ".psd1", ".groovy", ".gradle", ".sol", ".prolog", ".rkt", ".lisp", ".lsp", ".elm", ".purs", ".edn", "Dockerfile", "Makefile", "GNUmakefile", "CMakeLists.txt")


def _sym(ctx: ToolContext, ref: str):
    r = ctx.ws.book.resolve(str(ref))
    return r.symbol if r.ok else None


def _need(ctx, ref):
    """-> (symbol, error_result, note). Dotted import paths, typos and bare names are resolved/corrected; failures
    list the nearest REAL symbols instead of a bare 'no symbol'."""
    r = ctx.ws.book.resolve(str(ref))
    if r.unclear:   # never guess: the agent narrows the next reply to these ids
        ids = r.candidates
        msg = f"{ref!r} names more than one symbol. Call again with one of these full ids: {', '.join(ids)}"
        return None, ToolResult(False, msg, mutated=False, receipt={"symbol_choices": ids}), ""
    if r.ok:
        return r.symbol, None, r.note
    return None, ToolResult(False, r.error(ctx.ws.book), mutated=False), ""


def _workspace_path(root: Path, raw: str) -> tuple[str, Path]:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("path must be a non-empty string")
    raw = raw.strip().replace("\\", "/")
    base = root.resolve()
    candidate = Path(raw)
    try:
        resolved = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
        rel = resolved.relative_to(base).as_posix()
    except (OSError, ValueError):
        raise ValueError(f"{raw!r} is outside the workspace") from None
    if any(part.casefold().rstrip(". ") == ".git" for part in Path(rel).parts):
        raise ValueError(f"{raw!r} is inside a .git directory, which is never accessible")
    return rel or ".", resolved


def _noted(note: str, res: ToolResult) -> ToolResult:
    if note:
        res.output = note + "\n" + res.output
        if res.display is not None:
            res.display = note + "\n" + res.display
    return res


def _input_broker(ctx: ToolContext, code: str = "") -> InputBroker:
    task = ""
    session = getattr(ctx, "session", None)
    if session is not None and getattr(session, "turns", None):
        task = str(session.turns[-1].get("task", ""))
    return InputBroker(ask=getattr(ctx, "ask", None), llm=getattr(ctx, "llm", None),
                       task=task, code=code, emit=getattr(ctx, "emit", None))


def search_code(a, ctx):
    hits = ctx.ws.search.query(a["query"], int(a.get("k", 8)), include_tests=bool(a.get("tests", False)))
    if not hits:
        return ToolResult(True, "no matches")
    return ToolResult(True, "\n".join(f"{i} — {ctx.ws.index.symbols[i].signature[:90]}" for i, _ in hits))


PART_LINES = 110          # a symbol longer than this is served in parts (never silently truncated)
WHOLE_LINES = 140


def _related(ctx, s) -> str:
    g, idx = ctx.ws.graph, ctx.ws.index
    names = lambda ids: [idx.symbols[i].qualname for i in sorted(ids) if i in idx.symbols and idx.symbols[i].kind != "module"]
    callers, callees = names(g.callers(s.id)), names(g.callees(s.id))
    tests = g.tests_for([s.id])[:3]
    bits = []
    if callers:
        bits.append(f"callers({len(callers)}): " + ", ".join(callers[:5]))
    if callees:
        bits.append(f"callees({len(callees)}): " + ", ".join(callees[:6]))
    if tests:
        bits.append("tests: " + ", ".join(tests))
    return ("\n-- related: " + " | ".join(bits)) if bits else ""


def read_symbol(a, ctx):
    symbol_ref = str(a["symbol"])
    catalog = getattr(ctx.ws.index, "symbol_catalog", {})
    record = catalog.get(symbol_ref)
    if record is None:
        candidates = [item for item in catalog.values()
                      if item.get("source") != "python-ast" and item["name"] == symbol_ref]
        if len(candidates) == 1:
            record = candidates[0]
        elif len(candidates) > 1:
            ids = ", ".join(sorted(item["id"] for item in candidates[:8]))
            return ToolResult(False, f"ambiguous cross-language symbol {symbol_ref!r}; use one of: {ids}",
                              mutated=False)
    if record and record.get("source") != "python-ast":
        try:
            rel, path = _workspace_path(ctx.ws.sb.path, record["file"])
        except ValueError as exc:
            return ToolResult(False, f"invalid symbol path: {exc}", mutated=False)
        if not path.is_file() or is_sensitive_path(rel, ctx.ws.con.sensitive_excludes):
            return ToolResult(False, f"symbol source is unavailable: {rel}", mutated=False)
        lines = read_text(path).split("\n")
        symbol_start = max(1, int(record["lineno"]))
        symbol_end = min(len(lines), max(symbol_start, int(record.get("end_lineno") or symbol_start)))
        total = symbol_end - symbol_start + 1
        part = int(a.get("part", 0) or 0)
        if total <= PART_LINES and part in (0, 1):
            start, end, tag = symbol_start, symbol_end, ""
        else:
            n_parts = -(-total // PART_LINES)
            part = max(1, part)
            if part > n_parts:
                return ToolResult(False, f"{symbol_ref} has only {n_parts} part(s) of ~{PART_LINES} lines", mutated=False)
            start = symbol_start + (part - 1) * PART_LINES
            end = min(symbol_end, start + PART_LINES - 1)
            tag = f" [PART {part} of {n_parts}]"
        body = "\n".join(f"{number:>5}  {lines[number - 1]}"
                           for number in range(start, end + 1))
        label = f'{record["language"]} {record["kind"]} {record["qualified_name"]}'
        return ToolResult(
            True, f"# {rel}:{start}-{end} [{label}]{tag}\n{body}",
            [(f"{label} at {rel}:{start}-{end}", [rel])],
            reads=[(rel, start, end)],
        )
    s, err, note = _need(ctx, symbol_ref)
    if err:
        return err
    assert s is not None
    lines = ctx.ws.index.source(s).split("\n")
    total = len(lines)
    part = int(a.get("part", 0) or 0)
    if total <= WHOLE_LINES and part in (0, 1):
        src, tag = "\n".join(lines), ""
    else:
        n_parts = -(-total // PART_LINES)
        part = max(1, part)
        if part > n_parts:
            return ToolResult(False, f"{s.id} has only {n_parts} part(s) of ~{PART_LINES} lines", mutated=False)
        lo, hi = (part - 1) * PART_LINES, min(total, part * PART_LINES)
        src = "\n".join(lines[lo:hi])
        pmap = "; ".join(f"part {k}: line {s.lineno + (k - 1) * PART_LINES} {lines[(k - 1) * PART_LINES].strip()[:48]}" for k in range(1, n_parts + 1))
        tag = (f"  [PART {part} of {n_parts}, lines {s.lineno + lo}-{s.lineno + hi - 1}]\n"
               f"# PART MAP: {pmap}\n# the rest is NOT shown: call read_symbol(symbol, part=N) for every part you need before editing")
    out = f"# {s.file}:{s.lineno}-{s.end_lineno} [{s.qualname}]{tag}\n{src}" + (_related(ctx, s) if part in (0, 1) else "")
    shown = (s.lineno, s.end_lineno) if not tag else (s.lineno + lo, s.lineno + hi - 1)
    return _noted(note, ToolResult(True, out, [(f"{s.id} is `{s.signature}` at {s.file}:{s.lineno}-{s.end_lineno}", [s.file])],
                                   reads=[(s.file, shown[0], shown[1])]))


def list_symbols(a, ctx):
    path_filter = str(a.get("path", "") or "").replace("\\", "/").strip()
    query = str(a.get("query", "") or "").strip().lower()
    limit = min(max(1, int(a.get("limit", 60) or 60)), 200)
    # Preserve the SymbolBook's established fuzzy ranking for Python symbols.
    python_ids, python_total = ctx.ws.book.list(path_filter, str(a.get("query", "") or ""), 200)
    catalog = getattr(ctx.ws.index, "symbol_catalog", {})
    polyglot = []
    for record in catalog.values():
        if record.get("source") == "python-ast":
            continue
        file_path = record["file"]
        if path_filter and not (file_path == path_filter or file_path.startswith(path_filter.rstrip("/") + "/")):
            continue
        searchable = (record["name"] + " " + record["qualified_name"]).lower()
        if query and query not in searchable:
            continue
        polyglot.append(record)
    polyglot.sort(key=lambda item: (item["file"], item["lineno"], item["qualified_name"].lower()))
    combined = list(dict.fromkeys([*python_ids, *(item["id"] for item in polyglot)]))
    ids = combined[:limit]
    total = python_total + len(polyglot)
    if not ids:
        return ToolResult(True, f"no valid symbols match (repo has {len(catalog)} indexed symbols). Try a shorter query or a directory path.")
    more = f"\n…{total - len(ids)} more: narrow with path= or query=" if total > len(ids) else ""
    return ToolResult(True, f"{len(ids)} of {total} valid symbol ids:\n" + "\n".join(ids) + more)


def read_file(a, ctx):
    try:
        rel, p = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid read path: {exc}", mutated=False)
    if is_sensitive_path(rel, ctx.ws.con.sensitive_excludes):
        return ToolResult(False, f"blocked sensitive path: {rel}", mutated=False)
    if rel == "." or not p.is_file():
        return ToolResult(False, f"{a['path']} is not a file inside the repository" + gone_note(getattr(ctx.ws, "rejections", None), rel))
    if p.suffix.lower() == ".ipynb":
        return ToolResult(False, f"{rel} is a structured Jupyter notebook. Use read_notebook(path={rel!r}) to preserve cell boundaries, IDs and cell types.", mutated=False)
    lines = read_text(p).split("\n")
    start = max(1, int(a.get("start", 1)))
    end = min(len(lines), int(a.get("end", start + 599)), start + 1999)
    body = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(start, end + 1))
    return ToolResult(True, f"# {a['path']} lines {start}-{end} of {len(lines)}\n{body}", [(f"read {a['path']}:{start}-{end}", [a["path"]])],
                      reads=[(rel, start, end)])


def read_notebook(a, ctx):
    """Read a notebook using lossless, explicit cell delimiters rather than serialized JSON lines."""
    try:
        rel, path = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid notebook path: {exc}", mutated=False)
    if is_sensitive_path(rel, ctx.ws.con.sensitive_excludes) or not path.is_file() or path.suffix.lower() != ".ipynb":
        return ToolResult(False, "read_notebook requires an existing, non-sensitive .ipynb file", mutated=False)
    from ..adapters.notebook import render_notebook
    raw_index = a.get("cell_index")
    if raw_index is not None and (isinstance(raw_index, bool) or not isinstance(raw_index, int)):
        return ToolResult(False, "cell_index must be a zero-based integer", mutated=False)
    cell_index = raw_index
    cell_id = a.get("cell_id")
    if cell_id is not None and not isinstance(cell_id, str):
        return ToolResult(False, "cell_id must be a string", mutated=False)
    raw_start = a.get("start_cell", 0)
    raw_max = a.get("max_cells", 10)
    if (isinstance(raw_start, bool) or not isinstance(raw_start, int)
            or isinstance(raw_max, bool) or not isinstance(raw_max, int)):
        return ToolResult(False, "start_cell and max_cells must be integers", mutated=False)
    start_cell, max_cells = raw_start, raw_max
    result = render_notebook(path, read_text(path), cell_index=cell_index, cell_id=cell_id,
                             start_cell=start_cell, max_cells=max_cells)
    if not result.ok:
        return ToolResult(False, "notebook read rejected: " + "; ".join(result.diagnostics), mutated=False)
    # Only complete cell reads create opaque edit receipts. The model never has
    # to reconstruct expected_source from terminal-rendered text (which may add
    # presentation newlines that are not part of the notebook cell).
    output = result.output
    data = cast(dict[str, Any], result.data)
    assert data is not None
    cell_refs = cast(list[dict[str, Any]], data.get("cell_refs", []))
    if cell_refs and ctx.session is None:
        return ToolResult(False, "complete notebook cell reads require session state to issue a safe edit receipt",
                          mutated=False)
    if ctx.session is not None:
        for cell_ref in cell_refs:
            receipt = ctx.session.remember_notebook_cell(rel, cell_ref)
            if not receipt:
                return ToolResult(False, "could not issue notebook cell read receipt; re-read the cell",
                                  mutated=False)
            selector = ({"cell_id": cell_ref["id"]}
                        if cell_ref.get("id") else {"cell_index": cell_ref["index"]})
            selector_json = json.dumps(selector, ensure_ascii=False, separators=(",", ":"))
            marker = f"CELL_SELECTOR_JSON: {selector_json}"
            if marker not in output:
                ctx.session.invalidate_notebook_receipt(receipt)
                return ToolResult(False, "notebook read output did not contain its cell selector; no edit receipt issued",
                                  mutated=False)
            output = output.replace(marker, marker + "\nCELL_READ_RECEIPT: " + receipt, 1)
    return ToolResult(True, output, [(f"read notebook {rel} cells {data['indices']}", [rel])], reads=[(rel, None, None)])


GREP_MAX_PATTERN = 500        # characters
GREP_FILE_SECONDS = 2.0       # per-file search budget
GREP_TOTAL_SECONDS = 20.0     # whole-search budget


def grep(a, ctx):
    import time
    pattern = str(a["pattern"])
    if len(pattern) > GREP_MAX_PATTERN:
        return ToolResult(False, f"pattern too long ({len(pattern)} characters; the limit is {GREP_MAX_PATTERN})")
    try:
        rx = re.compile(pattern)
    except re.error as e:
        return ToolResult(False, f"bad regex: {e}")
    glob, hits, root = a.get("glob", "*"), [], ctx.ws.sb.path
    slow: list[str] = []
    total_deadline = time.monotonic() + GREP_TOTAL_SECONDS

    def finish(text: str) -> ToolResult:
        if slow:
            text += (f"\n…(skipped the rest of {len(slow)} file(s) after {GREP_FILE_SECONDS:g}s each: "
                     f"{', '.join(slow[:8])}; simplify the pattern)")
        return ToolResult(True, text)

    sensitive = ctx.ws.con.sensitive_excludes
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in SKIP_DIRS and
                 not is_sensitive_path((Path(dp) / d).relative_to(root), sensitive)]
        for f in sorted(fn):
            rel = (Path(dp) / f).relative_to(root).as_posix()
            if is_sensitive_path(rel, sensitive) or not f.endswith(TEXT_EXT) or not fnmatch.fnmatch(
                    rel, glob if "/" in glob or "*" in glob else f"*{glob}*"):
                continue
            if time.monotonic() > total_deadline:
                return finish(("\n".join(hits) + "\n" if hits else "") +
                              f"…(search stopped after {GREP_TOTAL_SECONDS:g}s; narrow the pattern or glob)")
            file_deadline = time.monotonic() + GREP_FILE_SECONDS
            try:
                for n, line in enumerate(read_text(Path(dp) / f).split("\n"), 1):
                    if rx.search(line):
                        hits.append(f"{rel}:{n}: {line.strip()[:140]}")
                        if len(hits) >= 80:
                            return finish("\n".join(hits) + "\n…(stopped at 80 hits; narrow the pattern or glob)")
                    if time.monotonic() > file_deadline:
                        slow.append(rel)
                        break
            except OSError:
                continue
    return finish("\n".join(hits) or "no matches")


def _rel(kind):
    def fn(a, ctx):
        s, err, note = _need(ctx, a["symbol"])
        if err:
            return err
        assert s is not None
        ids = sorted((ctx.ws.graph.callers if kind == "callers" else ctx.ws.graph.callees)(s.id))
        ids = [i for i in ids if i in ctx.ws.index.symbols and ctx.ws.index.symbols[i].kind != "module"]
        out = "\n".join(f"{ctx.ws.index.symbols[i].file}:{ctx.ws.index.symbols[i].lineno} {ctx.ws.index.symbols[i].qualname}" for i in ids)
        rels = []
        for i in ids[:12]:
            o = ctx.ws.index.symbols[i]
            rels.append((o.qualname, "uses", s.qualname, [s.file, o.file], (o.id, s.id)) if kind == "callers"
                        else (s.qualname, "uses", o.qualname, [s.file, o.file], (s.id, o.id)))
        return _noted(note, ToolResult(True, out or f"no {kind} found (static analysis; dynamic dispatch is invisible)",
                                       [(f"{s.qualname} has {len(ids)} {kind} (static)", [s.file])] if ids else [], rels))
    return fn


def impact(a, ctx):
    s, err, note = _need(ctx, a["symbol"])
    if err:
        return err
    assert s is not None
    imp = ctx.ws.graph.impact([s.id], int(a.get("depth", 3))) - {s.id}
    tests = ctx.ws.graph.tests_for([s.id])
    return _noted(note, ToolResult(True, f"{len(imp)} dependent symbols; impacted test files: {tests[:6] or 'none found'}"))


def reach(a, ctx):
    s, err, note = _need(ctx, a["symbol"])
    if err:
        return err
    assert s is not None
    rows = ctx.ws.graph.reach_report(s.id, ctx.ws.con.entry_points)
    if not rows:
        return ToolResult(False, "no such symbol")
    return _noted(note, ToolResult(True, "\n".join(f"{r['symbol']}: {r['status']}" for r in rows[:6])))


def repo_map(a, ctx):
    focus = [s.id for s in [_sym(ctx, a["focus"])] if s] if a.get("focus") else []
    budget = max(200, min(int(a.get("budget", 700) or 700), 3000))
    return ToolResult(True, render_repo_map(ctx.ws.graph, budget, focus) + f"\n-- {len(ctx.ws.book)} valid symbols in total; list_symbols(path=...) lists exact ids")


def overview(a, ctx):
    return ToolResult(True, ctx.ws.srag.overview(a["question"]))


def retrieve(a, ctx):
    plan = {"symbols": a.get("symbols", []), "queries": a.get("queries", []), "expand": a.get("expand", [])}
    text, _ = ctx.ws.srag.execute(plan, 900)
    return ToolResult(True, text or "nothing retrieved")


def run_tests(a, ctx):
    supplied = a.get("paths")
    if supplied is None or supplied == []:
        requested = ["tests"]
    elif not isinstance(supplied, list) or any(not isinstance(p, str) for p in supplied):
        return ToolResult(False, "NOT RUN — `paths` must be an array of test path strings", mutated=False)
    else:
        requested = supplied
    paths, invalid = [], []
    root = ctx.ws.sb.path
    for raw in requested:
        try:
            rel, path = _workspace_path(root, raw)
        except ValueError as exc:
            invalid.append(str(exc))
            continue
        if rel == "." or not path.exists() or not (path.is_file() or path.is_dir()):
            invalid.append(f"{raw!r} is not an existing file or directory in the workspace")
            continue
        paths.append(rel)
    if invalid:
        return ToolResult(False, "NOT RUN — invalid test path(s): " + "; ".join(invalid[:5]), mutated=False)
    if not paths:
        return ToolResult(False, "NOT RUN — no test paths supplied or resolved", mutated=False)
    paths = list(dict.fromkeys(paths))
    if ctx.perms is None:
        return ToolResult(False, "NOT RUN — test execution needs approval; no permission policy is attached", mutated=False)
    command = "pytest " + " ".join(paths) + (f" -k {a['k']}" if a.get("k") else "")
    authorized, reason = ctx.perms.authorize("run_tests", command, "sandbox")
    if not authorized:
        return ToolResult(False, f"NOT RUN — {reason}", mutated=False)
    extra = ["-k", str(a["k"])] if a.get("k") else []
    test_args = [sys.executable.replace("\\", "/"), "-m", "pytest", "-x", "-q", "--no-header",
                 "-p", "no:cacheprovider", "-rfE", *extra, "--", *paths]
    test_command = shlex.join(test_args)
    broker = _input_broker(ctx, test_command)
    execution = run_shell(test_command, ctx.ws.sb.path, ctx.cfg.test_timeout,
                          env={"PYTHONPATH": str(ctx.ws.sb.path), "PYTHONDONTWRITEBYTECODE": "1"},
                          input_handler=lambda prompt: broker.resolve(prompt, source="pytest"), isolate=False)
    rc, out = execution.rc, execution.output
    passed = rc == 0 and passed_count(out) != 0      # None: no summary line (cut output), trust the exit code
    if passed:
        status = "PASSED"
    elif rc == 0:
        status = "SKIPPED — no test passed (all selected tests were skipped); this does not verify anything"
    elif rc == 5:
        status = "SKIPPED — pytest collected no tests (exit 5)"
    elif rc == 124:
        status = "ERROR — pytest timed out"
    elif rc == 127 or "No module named pytest" in out:
        status = "NOT RUN — pytest is unavailable"
    else:
        status = f"FAILED — pytest exited {rc}"
    return ToolResult(passed, status + "\n" + compress_output(out, 2400), display=status + "\n" + out, mutated=False)


def python_eval(a, ctx):
    if ctx.perms is None:
        return ToolResult(False, "NOT RUN — Python execution needs approval; no permission policy is attached", mutated=False)
    authorized, reason = ctx.perms.authorize("python_eval", f"python -c {a['code']}", "sandbox")
    if not authorized:
        return ToolResult(False, f"NOT RUN — {reason}", mutated=False)
    broker = _input_broker(ctx, a["code"])
    execution = run_interactive_python(
        a["code"], ctx.ws.sb.path, timeout=60,
        env={"PYTHONPATH": str(ctx.ws.sb.path), "PYTHONDONTWRITEBYTECODE": "1"},
        broker=broker,
    )
    rc, out = execution.returncode, execution.output
    output = out.strip() or "(no output)"
    if execution.input_count:
        output += f"\n[input broker] serviced {execution.input_count} live input request(s)"
    if rc != 0:
        changed = ctx.ws.sb.changed_files()
        ctx.ws.sb.reset()
        rollback = (f"\n[sandbox] Python exited {rc}; {len(changed)} file change(s) were rolled back: "
                    + ", ".join(changed[:8])) if changed else ""
        return ToolResult(False, f"exit {rc}\n{output}{rollback}", mutated=False)

    adopted = ctx.ws.adopt_changes("python execution")
    if adopted["noop"]:
        return ToolResult(True, output, mutated=False)
    if not adopted["ok"]:
        bad = "; ".join(f"[{v.name}] {v.summary}" for v in adopted["verdicts"] if v.failed)
        detail = f"\n[sandbox] Python changes FAILED verification and were rolled back: {bad}"
        return ToolResult(False, output + detail, display=output + detail, mutated=False)

    files = adopted["files"]
    checks = " ".join(f"{v.name}={v.status}" for v in adopted["verdicts"])
    note = (f"\n[sandbox] {len(files)} file(s) changed by Python — "
            f"{_verification_label(adopted['verdicts'])} and committed: {', '.join(files)}"
            f"\nchecks: {checks}\n{adopted['diff']}")
    return ToolResult(True, output + note,
                      [(f"Python created or modified {', '.join(files)}", files)],
                      display=output + note, mutated=True)

def create_notebook_tool(a, ctx):
    """Create a new validated .ipynb file through the normal sandbox verification pipeline."""
    if ctx.perms is None or ctx.perms.mode == "plan":
        return ToolResult(False, "NOT RUN - notebook creation requires write permission", mutated=False)
    try:
        rel, path = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid notebook path: {exc}", mutated=False)
    if rel == "." or path.suffix.lower() != ".ipynb":
        return ToolResult(False, "create_notebook requires a new relative .ipynb path inside the workspace", mutated=False)
    if is_sensitive_path(rel, ctx.ws.con.sensitive_excludes):
        return ToolResult(False, f"blocked sensitive path: {rel}", mutated=False)
    if path.exists() or path.is_symlink():
        return ToolResult(False, f"notebook already exists; refusing to overwrite {rel}", mutated=False)

    from ..adapters.notebook import build_notebook
    built = build_notebook(path, a.get("cells") or [])
    if not built.ok:
        return ToolResult(False, "notebook creation rejected: " + "; ".join(built.diagnostics), mutated=False)
    title = str(a.get("title", f"create notebook {rel}"))[:80]
    change = Edit(rel, "", str(built.data), require_absent=True)
    return _edit_result(ctx.ws.try_edits([change], title=title), title)


def add_notebook_cell_tool(a, ctx):
    """Insert a new clean cell while preserving the notebook's existing cells and metadata."""
    if ctx.perms is None or ctx.perms.mode == "plan":
        return ToolResult(False, "NOT RUN - notebook cell insertion requires write permission", mutated=False)
    try:
        rel, path = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid notebook path: {exc}", mutated=False)
    if is_sensitive_path(rel, ctx.ws.con.sensitive_excludes) or not path.is_file() or path.suffix.lower() != ".ipynb":
        return ToolResult(False, "add_notebook_cell requires an existing, non-sensitive .ipynb file", mutated=False)

    from ..adapters.notebook import insert_notebook_cell
    original = read_text(path)
    result = insert_notebook_cell(
        path, original, a["cell_type"], a["source"], position=a.get("position"),
    )
    if not result.ok:
        return ToolResult(False, "notebook cell insertion rejected: " + "; ".join(result.diagnostics), mutated=False)
    position = a.get("position")
    where = f"at cell index {position}" if position is not None else "at the end"
    title = str(a.get("title", f"add {a['cell_type']} cell {where} in {rel}"))[:80]
    change = Edit(rel, "", str(result.data), expected=original, replace_file=True)
    edited = _edit_result(ctx.ws.try_edits([change], title=title), title)
    if edited.ok and ctx.session is not None:
        ctx.session.invalidate_notebook_cells(rel)
    return edited


def git_log(a, ctx):
    args = ["git", "log", "--oneline", f"-n{min(int(a.get('n', 5)), 15)}"] + (["--", a["path"]] if a.get("path") else [])
    rc, out = run(args, ctx.cfg.repo, 20)
    return ToolResult(rc == 0, out.strip() or "no history")


def _verification_label(verdicts) -> str:
    if any(v.name in {"tests", "contracts", "adapter-diagnostics"} and v.status == "PASSED" for v in verdicts):
        return "VERIFIED"
    return "ACCEPTED (WEAK: no tests or contracts passed)"


def _edit_result_text(r: dict, title: str) -> ToolResult:
    ran = " ".join(f"{v.name}={v.status}" for v in r["verdicts"])
    if r.get("notes"):
        ran += "\nnote: " + "\nnote: ".join(r["notes"])
    if r["ok"]:
        label = _verification_label(r["verdicts"])
        qualifier = "verified" if label == "VERIFIED" else "accepted with limited verification"
        return ToolResult(True, f"{label} and committed ({r['lines']} changed lines in {r['files']}). checks: {ran}",
                          [(f"edited {', '.join(r['files'])} — {title} ({qualifier})", r["files"])],
                          display=f"{label} and committed ({r['lines']} changed lines in {r['files']}). checks: {ran}\n{r['diff']}", mutated=True)
    bad = [v for v in r["verdicts"] if v.failed]
    detail = "\n".join(f"[{v.name}] {v.summary}" + (f"\n{v.detail}" if v.detail else "") for v in bad)
    guidance = ("\n" + r["guidance"]) if r.get("guidance") else ""      # what became of the edit, why, what to do (nsoh/rejections.py)
    return ToolResult(False, f"REJECTED and rolled back. checks: {ran}\n{detail}{guidance}", mutated=False)


def _receipted(res: ToolResult, r: dict) -> ToolResult:
    """Attach the structured workspace outcome so controllers never parse the result text."""
    res.receipt = {"committed": bool(r.get("ok")) and res.ok, "files": list(r.get("files") or []),
                   "verdicts": {v.name: v.status for v in r.get("verdicts") or []}}
    return res


def _edit_result(r: dict, title: str) -> ToolResult:
    return _receipted(_edit_result_text(r, title), r)


def edit(a, ctx):
    if ctx.perms and ctx.perms.mode == "plan":
        return ToolResult(False, "plan mode is read-only: describe the change you would make instead of calling edit")
    try:
        edits = []
        for e in a["edits"]:
            path = str(e["file"]).strip().replace("\\", "/")
            if path.lower().endswith(".ipynb"):
                return ToolResult(False, f"generic search/replace editing is disabled for {path}; use read_notebook for a CELL_READ_RECEIPT, then edit_notebook_cell with that receipt", mutated=False)
            if is_sensitive_path(path, ctx.ws.con.sensitive_excludes):
                return ToolResult(False, f"blocked sensitive path: {path}", mutated=False)
            edits.append(Edit(path[2:] if path.startswith("./") else path, str(e["search"]), str(e["replace"])))
    except (KeyError, TypeError) as e:
        return ToolResult(False, f"each edit needs file/search/replace ({e})")
    title = str(a.get("title", "agent edit"))[:80]
    return _edit_result(ctx.ws.try_edits(edits, title=title), title)


def write_file(a, ctx):
    if ctx.perms and ctx.perms.mode == "plan":
        return ToolResult(False, "plan mode is read-only: describe the file you would write instead of calling write_file")
    try:
        rel, p = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid write path: {exc}", mutated=False)
    if is_sensitive_path(rel, ctx.ws.con.sensitive_excludes):
        return ToolResult(False, f"blocked sensitive path: {rel}", mutated=False)
    if rel == "." or p.exists() and not p.is_file():
        return ToolResult(False, "invalid write path: expected a file inside the workspace", mutated=False)
    tf = read_tf(p) if p.exists() else None
    if p.exists() and (tf is None or not tf.existed):
        return ToolResult(False, f"cannot read existing file {rel}", mutated=False)
    if p.suffix.lower() == ".ipynb":
        return ToolResult(False, f"generic whole-file writes are disabled for {rel}; use read_notebook and edit_notebook_cell", mutated=False)
    old = tf.text if tf else None
    content = str(a["content"])
    ed = Edit(rel, "", content, require_absent=True) if old is None else \
        Edit(rel, "", content, expected=old, replace_file=True)
    title = str(a.get("title", f"write {rel}"))[:80]
    return _edit_result(ctx.ws.try_edits([ed], title=title), title)


def list_dir(a, ctx):
    root = Path(ctx.ws.sb.path).resolve()   # resolved once: entries below a resolved base must be relative to it
    base = (root / str(a.get("path", "."))).resolve()
    if root not in base.parents and base != root or not base.is_dir():
        return ToolResult(False, f"{a.get('path', '.')} is not a directory inside the repository")
    base_rel = base.relative_to(root).as_posix()
    if is_sensitive_path(base_rel, ctx.ws.con.sensitive_excludes):
        return ToolResult(False, f"blocked sensitive path: {base_rel}", mutated=False)
    depth, lines = max(1, min(int(a.get("depth", 2)), 6)), []

    def walk(d: Path, level: int):
        for e in sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name)):
            rel = e.relative_to(root).as_posix()
            if (e.name in SKIP_DIRS or e.name.endswith(".egg-info") or
                    is_sensitive_path(rel, ctx.ws.con.sensitive_excludes)):
                continue
            lines.append("  " * level + e.name + ("/" if e.is_dir() else ""))
            if e.is_dir() and level + 1 < depth and len(lines) < 400:
                walk(e, level + 1)
    walk(base, 0)
    return ToolResult(True, "\n".join(lines[:400]) + ("\n…(400 entries shown; list a subdirectory)" if len(lines) > 400 else "") or "(empty)")


def find_files(a, ctx):
    root, pat, hits = ctx.ws.sb.path, str(a["pattern"]), []
    sensitive = ctx.ws.con.sensitive_excludes
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in SKIP_DIRS and
                 not is_sensitive_path((Path(dp) / d).relative_to(root), sensitive)]
        for f in fn:
            rel = (Path(dp) / f).relative_to(root).as_posix()
            if is_sensitive_path(rel, sensitive):
                continue
            if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(f, pat) or (pat.lower() in rel.lower() and "*" not in pat):
                hits.append(rel)
    return ToolResult(True, "\n".join(sorted(hits)[:200]) or "no files match")


def shell(a, ctx):
    cmd, where = str(a["command"]).strip(), str(a.get("where", "sandbox"))
    if where not in ("sandbox", "repo"):
        return ToolResult(False, "`where` must be 'sandbox' (a disposable copy; the default) or 'repo' (your real working tree)")
    if not cmd:
        return ToolResult(False, "empty command")
    if ctx.perms is None:
        return ToolResult(False, "no permission policy attached; shell is unavailable here")
    ok, why = ctx.perms.authorize("shell", cmd, where)
    if not ok:
        return ToolResult(False, f"NOT RUN — {why}. Pick a read-only alternative, or ask the user.", mutated=False)
    cwd = ctx.ws.sb.path if where == "sandbox" else ctx.cfg.repo
    timeout = max(1, min(int(a.get("timeout", ctx.cfg.shell_timeout)), 1800))
    live = ctx.emit is not None
    broker = _input_broker(ctx, cmd)
    res = run_shell(cmd, cwd, timeout, env={"PYTHONPATH": str(cwd)},
                    on_line=(lambda l: ctx.emit("output", {"line": l})) if live else None,
                    input_handler=lambda prompt: broker.resolve(prompt, source="shell command"),
                    mode=where)
    ro = is_readonly(cmd, where)
    note, ok_all = "", res.rc == 0
    if not ro and where == "sandbox":
        if res.rc != 0:
            changed = ctx.ws.sb.changed_files()
            ctx.ws.sb.reset()
            if changed:
                note = f"\n[sandbox] command exited {res.rc}; {len(changed)} file change(s) were rolled back: {', '.join(changed[:8])}"
            ok_all = False
        else:
            r = ctx.ws.adopt_changes(f"shell: {cmd[:60]}")
            if not r["noop"]:
                if r["ok"]:
                    note = f"\n[sandbox] {len(r['files'])} file(s) changed by the command — {_verification_label(r['verdicts'])} and committed: {', '.join(r['files'])}\n{r['diff']}"
                else:
                    bad = "; ".join(f"[{v.name}] {v.summary}" for v in r["verdicts"] if v.failed)
                    note, ok_all = f"\n[sandbox] the command's file changes FAILED verification and were rolled back: {bad}", False
    elif not ro and where == "repo":
        ctx.ws.repo_dirty = True
        note = "\n[repo] ran in your REAL working tree; the sandbox is now out of date (the user can /sync)."
    iso = capability()
    isolation_note = ""
    if where == "sandbox":
        isolation_note = f"\n[isolation] {iso.mode}: {iso.description}"
    hint = command_hint(cmd, res.rc, res.output)
    hint_note = f"\n[hint] {hint}" if hint else ""        # last, so the model's bounded view (which keeps the tail) still shows it
    out = f"exit {res.rc} · {res.secs:.1f}s · {where}\n{res.output}{note}{isolation_note}{hint_note}"
    return ToolResult(ok_all, out, [(f"`{cmd}` exited {res.rc} ({where})", [])] if res.rc == 0 and not ro else [],
                      display=out, mutated=(not ro), streamed=live and bool(res.output))


def ask_user(a, ctx):
    if ctx.ask is None:
        return ToolResult(False, "no interactive user is attached; make a reasonable assumption, state it, and continue")
    ans = ctx.ask(str(a["question"]), [str(x) for x in (a.get("options") or [])])
    return ToolResult(True, f"user answered: {ans}" if ans else "the user gave no answer; make a reasonable assumption and continue", mutated=False)


def _editor(a, ctx, method: str, *, write: bool = False):
    if ctx.editor is None:
        return ToolResult(False, "no live Neovim editor bridge is attached; use :NsohAsk from the Neovim integration", mutated=False)
    if write:
        if ctx.perms is None:
            return ToolResult(False, "Neovim mutation needs approval; no permission policy is attached", mutated=False)
        ok, reason = ctx.perms.authorize("write", f"Neovim {method}: {json.dumps(a, ensure_ascii=False)[:500]}", "repo")
        if not ok:
            return ToolResult(False, f"Neovim mutation not approved: {reason}", mutated=False)
    try:
        result = ctx.editor(method, a)
    except Exception as exc:
        return ToolResult(False, f"Neovim {method} failed: {type(exc).__name__}: {exc}", mutated=False)
    return ToolResult(True, json.dumps(result, ensure_ascii=False, indent=2), mutated=write)


NVIM_ACTIONS = (
    "context", "buffers", "read_buffer", "write_buffer", "selection", "diagnostics",
    "workspace", "lsp", "command", "lua", "open_file", "terminal", "diffview",
)
NVIM_WRITE_ACTIONS = {"write_buffer", "lsp", "command", "lua", "open_file", "terminal", "diffview"}


def nvim(a, ctx):
    action = str(a.get("action") or "")
    if action not in NVIM_ACTIONS:
        return ToolResult(False, f"unknown Neovim action {action!r}; choose one of {', '.join(NVIM_ACTIONS)}", mutated=False)
    params = a.get("params") or {}
    if not isinstance(params, dict):
        return ToolResult(False, "Neovim params must be an object", mutated=False)
    return _editor(params, ctx, action, write=action in NVIM_WRITE_ACTIONS)


PAGE_CHARS = 6400


def recall_step(a, ctx):
    rec = ctx.session.step(int(a["n"])) if ctx.session else None
    if rec is None:
        return ToolResult(False, f"no stored step {a['n']}")
    body = rec["display"] or rec["obs"]
    freshness = ""
    ev = getattr(ctx.ws, "evidence", None)
    if rec.get("ev") and ev is not None:                      # compacted step: the original lives in the evidence store
        e = ev.get(rec["ev"])
        if e:
            body = e["text"]
            freshness = f" [source status={ev.status(rec['ev'], ctx.ws.index)}]"
    head = f"# step {rec['n']}: {rec['tool']}({json.dumps(rec['args'], ensure_ascii=False)}) {'ok' if rec['ok'] else 'FAILED'}{freshness}\n"
    # A page is never larger than what the model can see of one tool result, so a page is never clipped again.
    page = recall_page_chars(getattr(ctx, "view_chars", 0), PAGE_CHARS)
    bounds = _page_bounds(body, page)
    pages = len(bounds)
    part = int(a.get("part", 0) or 0)
    if part < 0 or part > pages:
        return ToolResult(False, f"step {rec['n']} output has only {pages} page(s) of up to {page} chars; use part=1..{pages}",
                          mutated=False)
    part = max(1, part)
    lo, hi = bounds[part - 1]
    chunk = body[lo:hi]
    if pages == 1:
        nxt = ""
    elif part < pages:
        nxt = f"\n[page {part} of {pages}; recall_step(n={rec['n']}, part={part + 1}) for the next page]"
    else:
        nxt = f"\n[page {part} of {pages}: end]"
    reads = []
    path = (rec.get("args") or {}).get("path") if rec["tool"] == "read_file" else None
    if rec["tool"] == "read_symbol":
        m = re.search(r"^# (\S+?):\d+-\d+ \[", body, re.MULTILINE)
        path = m.group(1) if m else None
    shown = shown_source_lines(rec["tool"], body, lo, hi) if rec["ok"] and path else None
    if shown:
        reads.append((str(path), shown[0], shown[1]))
    return ToolResult(True, head + chunk + nxt, mutated=False, reads=reads)


def tool_help(a, ctx):
    name = str(a["tool"]).strip()
    reg = default_registry()
    if name not in reg.tools:
        return ToolResult(False, f"unknown tool {name!r}; tools: {', '.join(reg.names())}", mutated=False)
    return ToolResult(True, ctx.ws.toolbook.help(name, reg.tools[name]), mutated=False)


def remember(a, ctx):
    if ctx.mem is None or getattr(ctx.mem, "semantic", None) is None:
        return ToolResult(False, "no memory manager attached", mutated=False)
    return ToolResult(True, f"saved note #{ctx.mem.semantic.add(a['note'])}", mutated=True)


def recall(a, ctx):
    notes = ctx.mem.semantic.recall(a["query"], 4)
    return ToolResult(True, "\n".join(f"- {n}" for n in notes) or "no matching notes")


def spec_check(a, ctx):
    sf = ctx.ws.con.spec_files[0] if ctx.ws.con.spec_files else "README.md"
    rep = check_readme(ctx.ws.index, ctx.ws.graph, ctx.ws.sb.path / sf)
    return ToolResult(True, "\n".join(f"[{f.severity}] {f.message}" for f in rep.findings[:10]) or "no drift found")


def language_symbols(a, ctx):
    """Search the unified cross-language symbol catalog."""
    path_filter = str(a.get("path", "") or "").replace("\\", "/").strip()
    name_filter = str(a.get("query", "") or "").strip().lower()
    language_filter = str(a.get("language", "") or "").strip().lower()
    index = ctx.ws.index
    catalog = getattr(index, "symbol_catalog", {})
    rows = []
    for symbol in catalog.values():
        if path_filter and symbol["file"] != path_filter:
            continue
        if language_filter and symbol["language"].lower() != language_filter:
            continue
        searchable = (symbol["name"] + " " + symbol["qualified_name"]).lower()
        if name_filter and name_filter not in searchable:
            continue
        rows.append(
            f'{symbol["id"]} [{symbol["language"]} {symbol["kind"]}] '
            f'{symbol["file"]}:{symbol["lineno"]}'
        )
    rows.sort(key=str.lower)
    if rows:
        return ToolResult(True, "\n".join(rows[:300]))
    if path_filter:
        files = [(path, info) for path, info in getattr(index, "language_files", {}).items()
                 if path == path_filter or path.startswith(path_filter.rstrip("/") + "/")]
        if files:
            status = []
            for path, info in files[:8]:
                capabilities = info.get("capabilities", {})
                state = "parser available" if capabilities.get("symbols") else "NOT RUN - parser unavailable"
                detail = "; ".join(info.get("diagnostics", []))
                status.append(f'{path} [{info.get("language", "unknown")}] {state}'
                              + (f": {detail}" if detail else ""))
            return ToolResult(True, "no indexed symbols matched; file status:\\n" + "\\n".join(status))
    return ToolResult(True, "no indexed symbols found")


def language_dependencies(a, ctx):
    """Report adapter-derived cross-language import edges, always labelled heuristic."""
    dependencies = ctx.ws.index.language_dependencies
    query = str(a.get("path", "") or "").replace("\\", "/").strip()
    if query:
        dependencies = [edge for edge in dependencies if edge["source"] == query]
    if not dependencies:
        return ToolResult(True, "no polyglot dependency references found")
    lines = []
    for edge in dependencies[:200]:
        target = edge["target"] or "[unresolved/external]"
        lines.append(f'{edge["source"]} -> {target}  ({edge["specifier"]}; {edge["confidence"]})')
    return ToolResult(True, "\n".join(lines))


def language_diagnostics(a, ctx):
    """Run the selected adapter's diagnostics against supplied text or current sandbox source."""
    try:
        rel, path = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid source path: {exc}", mutated=False)
    if is_sensitive_path(rel, ctx.ws.con.sensitive_excludes) or not path.is_file():
        return ToolResult(False, "diagnostics require an existing, non-sensitive workspace file", mutated=False)
    from ..adapters.registry import detect_adapter
    adapter = detect_adapter(path, ctx.ws.index.adapters)
    if adapter is None:
        return ToolResult(False, f"no language adapter registered for {rel}", mutated=False)
    if not adapter.capabilities().get("diagnostics", False):
        return ToolResult(False, f"NOT RUN - {adapter.language} diagnostics are unavailable on this machine",
                          mutated=False)
    if ctx.perms is None:
        return ToolResult(False, "NOT RUN - language diagnostics require permission policy", mutated=False)
    authorized, reason = ctx.perms.authorize("language_diagnostics", f"{adapter.language} diagnostics {rel}", "sandbox")
    if not authorized:
        return ToolResult(False, f"NOT RUN - {reason}", mutated=False)
    source = str(a["source"]) if "source" in a else read_text(path)
    result = adapter.diagnostics(path, source)
    output = result.output or "\n".join(result.diagnostics) or ("diagnostics passed" if result.ok else "diagnostics failed")
    return ToolResult(result.ok, f"[{adapter.language}] {output}", mutated=False)


def format_language(a, ctx):
    """Format proposed source text without modifying workspace files."""
    try:
        rel, path = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid source path: {exc}", mutated=False)
    if is_sensitive_path(rel, ctx.ws.con.sensitive_excludes) or not path.is_file():
        return ToolResult(False, "formatting requires an existing, non-sensitive workspace file", mutated=False)
    from ..adapters.registry import detect_adapter
    adapter = detect_adapter(path, ctx.ws.index.adapters)
    if adapter is None or not adapter.capabilities().get("format", False):
        return ToolResult(False, "NOT RUN - formatter capability is unavailable for this file", mutated=False)
    if ctx.perms is None:
        return ToolResult(False, "NOT RUN - formatting requires permission policy", mutated=False)
    authorized, reason = ctx.perms.authorize("language_format", f"{adapter.language} format {rel}", "sandbox")
    if not authorized:
        return ToolResult(False, f"NOT RUN - {reason}", mutated=False)
    source = str(a["source"]) if "source" in a else read_text(path)
    result = adapter.format(path, source)
    return ToolResult(result.ok, result.output or "\n".join(result.diagnostics), mutated=False)


def edit_notebook_cell(a, ctx):
    """Replace one cell using a harness-issued read receipt and source fingerprint."""
    try:
        rel, path = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid notebook path: {exc}", mutated=False)
    if is_sensitive_path(rel, ctx.ws.con.sensitive_excludes) or not path.is_file() or path.suffix.lower() != ".ipynb":
        return ToolResult(False, "cell editing requires an existing, non-sensitive .ipynb file", mutated=False)
    if ctx.perms is None or ctx.perms.mode == "plan":
        return ToolResult(False, "NOT RUN - notebook editing is unavailable without write permission", mutated=False)
    if ctx.session is None:
        return ToolResult(False, "notebook editing requires a session-backed read receipt; read the target cell again",
                          mutated=False)
    receipt = a.get("read_receipt")
    if not isinstance(receipt, str) or not receipt:
        return ToolResult(False, "read_receipt from a complete read_notebook cell read is required", mutated=False)
    ref, reason = ctx.session.resolve_notebook_receipt(rel, receipt)
    if ref is None:
        return ToolResult(False, reason, mutated=False)

    from ..adapters.registry import detect_adapter
    adapter = detect_adapter(path, ctx.ws.index.adapters)
    if adapter is None or not adapter.capabilities().get("edit", False):
        return ToolResult(False, "notebook adapter does not support cell editing", mutated=False)

    cell_index = ref.get("index")
    cell_id = ref.get("id")
    original = read_text(path)
    operation = {
        "cell_index": cell_index if not cell_id else None,
        "cell_id": cell_id,
        "source": a["source"],
        "expected_source_sha256": ref["source_sha256"],
    }
    # Pass the same snapshot used as the workspace's expected-content guard.
    # The old adapter.edit() reopened the notebook a second time, creating a
    # read/compare/apply window in which two different snapshots could be mixed.
    edit_from_text = getattr(adapter, "edit_from_text", None)
    if not callable(edit_from_text):
        return ToolResult(False, "notebook adapter lacks snapshot-safe editing support", mutated=False)
    result = edit_from_text(path, original, operation)
    if not result.ok:
        diagnostic = "; ".join(result.diagnostics)
        if "stale notebook cell" in diagnostic.lower():
            ctx.session.invalidate_notebook_receipt(receipt)
        return ToolResult(False, "notebook edit rejected: " + diagnostic, mutated=False)

    selector = f"cell_id={cell_id!r}" if cell_id else f"cell_index={cell_index}"
    title = str(a.get("title", f"edit notebook {selector} in {rel}"))[:80]
    change = Edit(rel, "", str(result.data), expected=original, replace_file=True)
    edited = _edit_result(ctx.ws.try_edits([change], title=title), title)
    if edited.ok:
        ctx.session.invalidate_notebook_cells(rel)
    return edited


def _settle_execution_changes(ctx, title: str, rc: int) -> tuple[str, bool, bool]:
    """Roll back or adopt sandbox files an executed program left behind, as the shell tool does.

    Returns (note, ok, mutated)."""
    sb = ctx.ws.sb
    if rc != 0:
        changed = sb.changed_files()
        if not changed:
            return "", True, False
        sb.reset()
        return (f"\n[sandbox] program exited {rc}; {len(changed)} file change(s) were rolled back: "
                f"{', '.join(changed[:8])}", True, True)
    r = ctx.ws.adopt_changes(title)
    if r["noop"]:
        return "", True, False
    if r["ok"]:
        return (f"\n[sandbox] {len(r['files'])} file(s) changed by the program — "
                f"{_verification_label(r['verdicts'])} and committed: {', '.join(r['files'])}\n{r['diff']}",
                True, True)
    bad = "; ".join(f"[{v.name}] {v.summary}" for v in r["verdicts"] if v.failed)
    return f"\n[sandbox] the program's file changes FAILED verification and were rolled back: {bad}", False, True


def execute_language(a, ctx):
    """Execute supported source through the sandbox shell and its configured isolation wrapper."""
    try:
        rel, path = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid execution path: {exc}", mutated=False)
    if is_sensitive_path(rel, ctx.ws.con.sensitive_excludes) or not path.is_file():
        return ToolResult(False, "execution requires an existing, non-sensitive workspace file", mutated=False)
    from ..adapters.registry import detect_adapter
    adapter = detect_adapter(path, ctx.ws.index.adapters)
    if adapter is None or adapter.language in {"python", "jupyter"}:
        return ToolResult(False, "no polyglot execution route for this file; use python_eval or execute_notebook",
                          mutated=False)
    if path.suffix.lower() in {".h", ".hpp", ".hh", ".hxx", ".h++"}:
        return ToolResult(False, "header files cannot be executed directly; compile a source translation unit",
                          mutated=False)
    if not adapter.capabilities().get("execute", False):
        return ToolResult(False, f"NOT RUN - {adapter.language} runtime/compiler is unavailable", mutated=False)
    if ctx.perms is None:
        return ToolResult(False, "NOT RUN - language execution requires permission policy", mutated=False)
    timeout = max(1, min(int(a.get("timeout", 120)), 1800))
    root = ctx.ws.sb.path

    def quote(value):
        # run_shell tokenizes with POSIX shlex on every platform.
        return shlex.quote(str(value).replace("\\", "/"))

    language = adapter.language
    if language == "lua":
        runtime = shutil.which("lua") or shutil.which("luajit")
        if not runtime:
            return ToolResult(False, "NOT RUN - Lua/LuaJIT runtime unavailable", mutated=False)
        commands = [[runtime, str(path)]]
    elif language == "javascript":
        runtime = shutil.which("node")
        commands = [[runtime, str(path)]]
    elif language == "typescript":
        runtime = shutil.which("tsx") or shutil.which("ts-node")
        commands = [[runtime, str(path)]]
    elif language in {"c", "cpp"}:
        runtime = (shutil.which("clang") or shutil.which("gcc")) if language == "c" else (
            shutil.which("clang++") or shutil.which("g++"))
        with tempfile.TemporaryDirectory(prefix=".nsoh-polyglot-", dir=root) as td:
            binary = Path(td) / ("program.exe" if os.name == "nt" else "program")
            compile_cmd = " ".join(quote(x) for x in [runtime, str(path), "-o", str(binary)])
            run_cmd = quote(binary)
            authorized, reason = ctx.perms.authorize("execute_language",
                f"{language} compile and execute {rel}", "sandbox")
            if not authorized:
                return ToolResult(False, f"NOT RUN - {reason}", mutated=False)
            built = run_shell(compile_cmd, root, timeout, env={"PYTHONDONTWRITEBYTECODE": "1"})
            if built.rc != 0:
                result = None
            else:
                broker = _input_broker(ctx, read_text(path))
                result = run_shell(run_cmd, root, timeout, env={"PYTHONDONTWRITEBYTECODE": "1"},
                                   input_handler=lambda prompt: broker.resolve(prompt, source=language))
        # The temporary build directory is gone here, so only the program's own files remain to settle.
        note, settled_ok, mutated = _settle_execution_changes(
            ctx, f"execute_language: {rel}", built.rc if result is None else result.rc)
        if result is None:
            return ToolResult(False, f"[{language}] compile failed\n{built.output}{note}", mutated=mutated)
        iso = capability()
        return ToolResult(result.rc == 0 and settled_ok,
            f"[{language}] exit {result.rc} · {result.secs:.1f}s\n{result.output}{note}\n[isolation] {iso.mode}: {iso.description}",
            mutated=mutated)
    elif language == "matlab":
        octave, matlab = shutil.which("octave"), shutil.which("matlab")
        if octave:
            commands = [[octave, "--quiet", str(path)]]
        elif matlab:
            escaped = str(path).replace("'", "''")
            commands = [[matlab, "-batch", f"run('{escaped}')"]]
        else:
            return ToolResult(False, "NOT RUN - MATLAB/Octave runtime unavailable", mutated=False)
    else:
        return ToolResult(False, f"no execution command registered for {language}", mutated=False)

    command = " ".join(quote(part) for part in commands[0])
    authorized, reason = ctx.perms.authorize("execute_language", f"{language} execute {rel}", "sandbox")
    if not authorized:
        return ToolResult(False, f"NOT RUN - {reason}", mutated=False)
    broker = _input_broker(ctx, read_text(path))
    result = run_shell(command, root, timeout, env={"PYTHONDONTWRITEBYTECODE": "1"},
                       input_handler=lambda prompt: broker.resolve(prompt, source=language))
    note, settled_ok, mutated = _settle_execution_changes(ctx, f"execute_language: {rel}", result.rc)
    iso = capability()
    return ToolResult(result.rc == 0 and settled_ok,
        f"[{language}] exit {result.rc} · {result.secs:.1f}s\n{result.output}{note}\n[isolation] {iso.mode}: {iso.description}",
        mutated=mutated)


def execute_notebook_tool(a, ctx):
    from ..adapters.notebook import execute_notebook
    try:
        rel, path = _workspace_path(ctx.ws.sb.path, a["path"])
    except ValueError as exc:
        return ToolResult(False, f"invalid notebook path: {exc}", mutated=False)
    if not path.is_file() or path.suffix.lower() != ".ipynb":
        return ToolResult(False, "NOT RUN - expected an existing .ipynb file inside the sandbox",
                          mutated=False)
    if ctx.perms is None:
        return ToolResult(False, "NOT RUN - notebook execution needs approval; no permission policy is attached",
                          mutated=False)
    authorized, reason = ctx.perms.authorize("execute_notebook",
                                             f"jupyter execute {rel}",
                                             "sandbox")
    if not authorized:
        return ToolResult(False, f"NOT RUN - {reason}", mutated=False)
    timeout = max(1, min(int(a.get("timeout", 600)), 3600))
    input_values = a.get("input_values")
    if input_values is None:
        broker = _input_broker(ctx, read_text(path))
        input_handler = lambda prompt, secret=False: broker.resolve(
            prompt, secret=secret, source="Jupyter notebook")
        result = execute_notebook(path, ctx.ws.sb.path, timeout, input_handler=input_handler)
    else:
        # Explicit values remain supported for deterministic/non-interactive runs.
        result = execute_notebook(path, ctx.ws.sb.path, timeout, input_values=input_values)
    status = "PASSED" if result.ok else ("NOT RUN" if "NOT RUN" in result.output else "FAILED")
    if result.output:
        output = (result.output if result.output.startswith(("PASSED -", "NOT RUN -", "FAILED -"))
                  else f"{status} - {result.output}")
    else:
        output = status
    if result.diagnostics:
        output += "\n" + "\n".join(result.diagnostics)
    iso = capability()
    output += f"\n[isolation] {iso.mode}: {iso.description}"
    return ToolResult(result.ok, output, mutated=False)


def graph_add_node(a, ctx):
    got = ctx.got
    if got is None:
        return ToolResult(False, "graph state is unavailable in this context")
    errors = got.apply_ops([{"op": "add", "kind": a["kind"], "text": a["text"],
                             **({"parent": a["parent"]} if a.get("parent") else {}),
                             **({"score": a["score"]} if "score" in a else {})}], ctx.session.step_no if ctx.session else 0)
    if errors:
        return ToolResult(False, "; ".join(errors))
    changed = [n for n in got.changes if n and n[0] == "add"]
    node = changed[0][1] if changed else None
    return ToolResult(True, f"graph node {node.id}: {node.kind} {node.text}" if node else "graph node added",
                      mutated=False)


def graph_attach_evidence(a, ctx):
    got = ctx.got
    if got is None:
        return ToolResult(False, "graph state is unavailable in this context")
    errors = got.apply_ops([{"op": "evidence", "id": a["id"], "stance": a["stance"],
                             "text": a["text"], "source": a["source"]}],
                           ctx.session.step_no if ctx.session else 0)
    if errors:
        return ToolResult(False, "; ".join(errors))
    return ToolResult(True, f"attached {a['stance']} evidence to {a['id']}", mutated=False)


def graph_update_status(a, ctx):
    got = ctx.got
    if got is None:
        return ToolResult(False, "graph state is unavailable in this context")
    errors = got.apply_ops([{"op": "status", "id": a["id"], "status": a["status"]}],
                           ctx.session.step_no if ctx.session else 0)
    if errors:
        return ToolResult(False, "; ".join(errors))
    return ToolResult(True, f"graph node {a['id']} is now {a['status']}", mutated=False)


def graph_get_state(a, ctx):
    got = ctx.got
    if got is None:
        return ToolResult(False, "graph state is unavailable in this context")
    budget = max(100, min(int(a.get("budget", 1500)), 12000))
    return ToolResult(True, got.render(budget), mutated=False)


def graph_get_node(a, ctx):
    got = ctx.got
    if got is None:
        return ToolResult(False, "graph state is unavailable in this context")
    node = got.nodes.get(a["id"])
    if node is None:
        return ToolResult(False, f"unknown graph node {a['id']}")
    return ToolResult(True, json.dumps({"id": node.id, "kind": node.kind, "text": node.text,
                                        "status": node.status, "score": node.score,
                                        "parents": node.parents, "sources": node.sources}),
                      mutated=False)


S, I, A, O = "string", "integer", "array", "object"
T = Tool
BUILTIN = [
    T("search_code", "hybrid search over Python AST symbols (names, docs, params); use language_symbols for polyglot files", {"query": (S, True, "keywords"), "k": (I, False, "max results"), "tests": ("boolean", False, "include tests")}, search_code),
    T("read_symbol", "read the source span for one indexed symbol across languages; Python symbols also include related context. Argument is a symbol id like pkg/core.py::Calculator.total or a bare name; NOT a module or import path. Long Python symbols come in parts (part=N)", {"symbol": (S, True, "symbol reference"), "part": (I, False, "page of a long symbol, default 1")}, read_symbol),
    T("list_symbols", "list indexed symbol ids across Python and all registered language adapters", {"path": (S, False, "dir or file prefix"), "query": (S, False, "keywords"), "limit": (I, False, "max ids, default 60")}, list_symbols),
    T("read_file", "numbered lines of a text source file; use read_notebook for .ipynb files", {"path": (S, True, "relative path"), "start": (I, False, "first line"), "end": (I, False, "last line")}, read_file),
    T("read_notebook", "first call lists a compact inventory of explicitly delimited cells. Each cell includes CELL_INDEX and copyable CELL_SELECTOR_JSON; copy that selector into edit_notebook_cell. Select cell_id OR cell_index to read complete source; use start_cell/max_cells to page through larger notebooks", {"path": (S, True, "relative .ipynb path"), "cell_index": (I, False, "optional zero-based cell index for complete source"), "cell_id": (S, False, "optional stable cell ID for complete source; do not combine with cell_index"), "start_cell": (I, False, "inventory page start index, default 0"), "max_cells": (I, False, "inventory page size, 1-40, default 10")}, read_notebook),
    T("grep", "regex search across text source files; .ipynb files are excluded, use read_notebook to search within cell structure", {"pattern": (S, True, "python regex"), "glob": (S, False, "path glob, default * across supported text files")}, grep),
    T("find_callers", "who references this symbol (static)", {"symbol": (S, True, "symbol")}, _rel("callers")),
    T("find_callees", "what this symbol references (static)", {"symbol": (S, True, "symbol")}, _rel("callees")),
    T("impact", "dependents and impacted test files for a symbol", {"symbol": (S, True, "symbol"), "depth": (I, False, "hops")}, impact),
    T("reach", "is this symbol production-reachable, test-only or unreachable", {"symbol": (S, True, "symbol")}, reach),
    T("repo_map", "ranked skeleton of the repo, optionally focused on a symbol", {"focus": (S, False, "symbol"), "budget": (I, False, "tokens, default 700, max 3000")}, repo_map),
    T("overview", "global view: graph communities relevant to a question", {"question": (S, True, "question")}, overview),
    T("retrieve", "structured RAG: typed retrieval plan -> symbol cards", {"symbols": (A, False, "exact identifiers"), "queries": (A, False, "keyword queries"), "expand": (A, False, "[{symbol, rel: callers|callees|tests|siblings}]")}, retrieve),
    T("list_dir", "directory tree", {"path": (S, False, "relative dir, default ."), "depth": (I, False, "levels, default 2")}, list_dir),
    T("find_files", "find files by glob or name fragment", {"pattern": (S, True, "e.g. *.yaml or evoformer")}, find_files),
    T("run_tests", "run pytest on paths inside the sandbox; flushed runtime prompts are brokered when unambiguous or routed to the user (requires test-execution permission)", {"paths": (A, False, "test files/dirs"), "k": (S, False, "pytest -k expression")}, run_tests, readonly=False),
    T("python_eval", "run a Python snippet in the sandbox; live input() and getpass.getpass() prompts are brokered to the agent when safe or to the user otherwise (requires execution permission)", {"code": (S, True, "python source")}, python_eval, readonly=False),
    T("execute_notebook", "execute a Jupyter notebook in a live kernel; input() uses the Jupyter stdin protocol and is brokered when safe or routed to the user. Optional input_values supports deterministic runs (requires execution permission)", {"path": (S, True, "relative .ipynb path"), "timeout": (I, False, "seconds, default 600"), "input_values": (A, False, "strings supplied to successive input() prompts in notebook execution order")}, execute_notebook_tool, readonly=False, param_schemas={"input_values": {"type": "array", "maxItems": 100, "items": {"type": "string", "maxLength": 4096}}}),
    T("create_notebook", "create a validated Python Jupyter notebook from optional initial cells; code cells start unexecuted; refuses overwrites",
      {"path": (S, True, "new relative .ipynb path"), "cells": (A, False, "array of {cell_type, source, optional metadata}"), "title": (S, False, "short edit description")},
      create_notebook_tool, readonly=False,
      param_schemas={"cells": {"type":"array","maxItems":100,"items":{"type":"object","required":["cell_type","source"],"properties":{"cell_type":{"type":"string","enum":["code","markdown","raw"]},"source":{"type":"string"},"metadata":{"type":"object"}},"additionalProperties":False}}}),
    T("add_notebook_cell", "append or insert a code, markdown or raw cell; validates and verifies the notebook",
      {"path": (S, True, ".ipynb path"), "cell_type": (S, True, "code|markdown|raw"), "source": (S, True, "new cell source"), "position": (I, False, "zero-based insertion position; default append"), "title": (S, False, "short edit description")},
      add_notebook_cell_tool, readonly=False,
      param_schemas={"cell_type": {"type": "string", "enum": ["code", "markdown", "raw"]}}),
    T("edit_notebook_cell", "replace exactly one Jupyter cell using the opaque CELL_READ_RECEIPT from a complete read_notebook cell read. The receipt binds path, cell identity and exact source fingerprint; stale content is rejected without reconstructing source from rendered text. Never infer the last cell. Preserves metadata and clears stale code outputs (requires write permission)", {"path": (S, True, "relative .ipynb path"), "read_receipt": (S, True, "32-character opaque CELL_READ_RECEIPT issued by read_notebook for this exact path and cell"), "source": (S, True, "complete replacement source for that cell"), "title": (S, False, "short edit description")}, edit_notebook_cell, readonly=False, param_schemas={"read_receipt": {"type": "string", "pattern": "^[0-9a-f]{32}$"}}),
    T("language_symbols", "search the unified symbol catalog across Python and every registered language adapter", {"path": (S, False, "optional relative file path"), "query": (S, False, "optional case-insensitive symbol-name or qualified-name filter"), "language": (S, False, "optional language filter such as lua, python, rust or go")}, language_symbols),
    T("language_dependencies", "show best-effort local import/include relationships across indexed non-Python files; each edge reports heuristic or parser-derived confidence and is non-authoritative", {"path": (S, False, "optional source file filter")}, language_dependencies),
    T("language_diagnostics", "run language-specific diagnostics on current or proposed source text (requires permission)", {"path": (S, True, "relative source file"), "source": (S, False, "optional proposed source buffer")}, language_diagnostics),
    T("format_language", "format current or proposed source text using an available language formatter; returns text without writing it (requires permission)", {"path": (S, True, "relative source file"), "source": (S, False, "optional proposed source buffer")}, format_language),
    T("execute_language", "execute Lua, JavaScript, TypeScript, C, C++ or MATLAB/Octave source in the sandbox; flushed runtime prompts are brokered when detectable (requires approval)", {"path": (S, True, "relative source file"), "timeout": (I, False, "seconds, default 120")}, execute_language, readonly=False),
    T("shell", "run a shell command (like a terminal) with brokered, flushed input prompts. where=sandbox (default, disposable copy) or repo (your real tree). Read-only commands run freely; others need the user's approval; file changes in the sandbox are verified or rolled back",
      {"command": (S, True, "shell command line"), "where": (S, False, "sandbox|repo"), "timeout": (I, False, "seconds, default 1800")}, shell, readonly=False),
    T("git_log", "recent commits for the repo or a path", {"path": (S, False, "path"), "n": (I, False, "count")}, git_log),
    T("edit", "apply search/replace edits to ordinary text files only; use edit_notebook_cell for .ipynb; changes are verified and committed or rolled back",
      {"edits": (A, True, "[{file, search, replace}]"), "title": (S, False, "short description")}, edit, readonly=False),
    T("write_file", "create or overwrite ordinary text files in the sandbox; .ipynb files require edit_notebook_cell; verified like edit",
      {"path": (S, True, "relative path"), "content": (S, True, "full file content"), "title": (S, False, "short description")}, write_file, readonly=False),
    T("ask_user", "ask the human a clarifying question and wait for the answer", {"question": (S, True, "the question"), "options": (A, False, "optional choices")}, ask_user, local_only=True),
    T("nvim", "operate on the live Neovim editor; params depend on action. Read actions inspect editor state; mutations require approval.",
      {"action": (S, True, "Neovim action"), "params": (O, False, "action-specific params")},
      nvim, readonly=False, local_only=True,
      param_schemas={"action": {"type": "string", "enum": list(NVIM_ACTIONS)}}),
    T("recall_step", "full, untruncated output of an earlier step in this session (long outputs come in pages: part=N)", {"n": (I, True, "step number"), "part": (I, False, "page, default 1")}, recall_step, local_only=True),
    T("tool_help", "how to call a tool: signature, example, arguments that worked on this repo, known pitfalls", {"tool": (S, True, "tool name")}, tool_help),
    T("remember", "save a durable project note", {"note": (S, True, "text")}, remember, readonly=False),
    T("recall", "search saved project notes", {"query": (S, True, "keywords")}, recall),
    T("spec_check", "check README snippets/claims against the code", {}, spec_check),
    T("graph_add_node", "add a subgoal, hypothesis, action, or result to the reasoning graph",
      {"kind": (S, True, "subgoal|hypothesis|action|result"), "text": (S, True, "node text"),
       "parent": (S, False, "optional parent node id"), "score": ("number", False, "0.0-1.0 score")}, graph_add_node),
    T("graph_attach_evidence", "attach source-backed evidence to a hypothesis",
      {"id": (S, True, "hypothesis node id"), "stance": (S, True, "supports|refutes"),
       "text": (S, True, "evidence summary"), "source": (I, True, "executed step number")}, graph_attach_evidence),
    T("graph_update_status", "update a graph node status",
      {"id": (S, True, "node id"), "status": (S, True, "open|supported|refuted|done|blocked")}, graph_update_status),
    T("graph_get_state", "read the compact reasoning graph state",
      {"budget": (I, False, "render budget, default 1500")}, graph_get_state),
    T("graph_get_node", "read one reasoning graph node",
      {"id": (S, True, "node id")}, graph_get_node),
]


BUILTIN.extend(WEB_TOOLS)


def default_registry() -> Registry:
    return Registry(BUILTIN)
