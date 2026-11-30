"""Built-in tools: structural navigation, retrieval, execution, verified editing, memory."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
from pathlib import Path

from ..index.repomap import render_repo_map
from ..index.spec import check_readme
from ..index.store import SKIP_DIRS
from ..patching.edits import Edit
from ..shell import run_shell
from ..textio import read_file as read_tf, read_text, write_text as put_text
from ..permissions import is_readonly
from ..util import run
from ..verify.traceback import compress_output
from .registry import Registry, Tool, ToolContext, ToolResult

TEXT_EXT = (".py", ".md", ".toml", ".json", ".yml", ".yaml", ".txt", ".cfg")


def _sym(ctx: ToolContext, ref: str):
    r = ctx.ws.book.resolve(str(ref))
    return r.symbol if r.ok else None


def _need(ctx, ref):
    """-> (symbol, error_result, note). Dotted import paths, typos and bare names are resolved/corrected; failures
    list the nearest REAL symbols instead of a bare 'no symbol'."""
    r = ctx.ws.book.resolve(str(ref))
    if r.ok:
        return r.symbol, None, r.note
    return None, ToolResult(False, r.error(ctx.ws.book), mutated=False), ""


def _noted(note: str, res: ToolResult) -> ToolResult:
    if note:
        res.output = note + "\n" + res.output
        if res.display is not None:
            res.display = note + "\n" + res.display
    return res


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
    s, err, note = _need(ctx, a["symbol"])
    if err:
        return err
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
    return _noted(note, ToolResult(True, out, [(f"{s.id} is `{s.signature}` at {s.file}:{s.lineno}-{s.end_lineno}", [s.file])]))


def list_symbols(a, ctx):
    ids, total = ctx.ws.book.list(str(a.get("path", "") or ""), str(a.get("query", "") or ""), min(int(a.get("limit", 60) or 60), 200))
    if not ids:
        return ToolResult(True, f"no valid symbols match (repo has {len(ctx.ws.book)} symbols). Try a shorter query or a directory path.")
    more = f"\n…{total - len(ids)} more: narrow with path= or query=" if total > len(ids) else ""
    return ToolResult(True, f"{len(ids)} of {total} valid symbol ids:\n" + "\n".join(ids) + more)


def read_file(a, ctx):
    p = (ctx.ws.sb.path / a["path"]).resolve()
    if ctx.ws.sb.path.resolve() not in p.parents or not p.is_file():
        return ToolResult(False, f"{a['path']} is not a file inside the repository")
    lines = read_text(p).split("\n")
    start = max(1, int(a.get("start", 1)))
    end = min(len(lines), int(a.get("end", start + 599)), start + 1999)
    body = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(start, end + 1))
    return ToolResult(True, f"# {a['path']} lines {start}-{end} of {len(lines)}\n{body}", [(f"read {a['path']}:{start}-{end}", [a["path"]])])


def grep(a, ctx):
    try:
        rx = re.compile(a["pattern"])
    except re.error as e:
        return ToolResult(False, f"bad regex: {e}")
    glob, hits, root = a.get("glob", "*.py"), [], ctx.ws.sb.path
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        for f in sorted(fn):
            rel = (Path(dp) / f).relative_to(root).as_posix()
            if not f.endswith(TEXT_EXT) or not fnmatch.fnmatch(rel, glob if "/" in glob or "*" in glob else f"*{glob}*"):
                continue
            try:
                for n, line in enumerate(read_text(Path(dp) / f).split("\n"), 1):
                    if rx.search(line):
                        hits.append(f"{rel}:{n}: {line.strip()[:140]}")
                        if len(hits) >= 80:
                            return ToolResult(True, "\n".join(hits) + "\n…(stopped at 80 hits; narrow the pattern or glob)")
            except OSError:
                continue
    return ToolResult(True, "\n".join(hits) or "no matches")


def _rel(kind):
    def fn(a, ctx):
        s, err, note = _need(ctx, a["symbol"])
        if err:
            return err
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
    imp = ctx.ws.graph.impact([s.id], int(a.get("depth", 3))) - {s.id}
    tests = ctx.ws.graph.tests_for([s.id])
    return _noted(note, ToolResult(True, f"{len(imp)} dependent symbols; impacted test files: {tests[:6] or 'none found'}"))


def reach(a, ctx):
    s, err, note = _need(ctx, a["symbol"])
    if err:
        return err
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
    paths = [p for p in a.get("paths", []) if (ctx.ws.sb.path / p).exists()] or ["tests"]
    extra = ["-k", str(a["k"])] if a.get("k") else []
    rc, out = run([sys.executable, "-m", "pytest", "-x", "-q", "--no-header", "-p", "no:cacheprovider", "-rfE", *extra, *paths],
                  ctx.ws.sb.path, ctx.cfg.test_timeout, env={"PYTHONPATH": str(ctx.ws.sb.path), "PYTHONDONTWRITEBYTECODE": "1"})
    head = "PASSED\n" if rc == 0 else f"exit {rc}\n"
    return ToolResult(rc in (0, 5), head + compress_output(out, 2400), display=head + out, mutated=False)


def python_eval(a, ctx):
    rc, out = run([sys.executable, "-c", a["code"]], ctx.ws.sb.path, 60, env={"PYTHONPATH": str(ctx.ws.sb.path), "PYTHONDONTWRITEBYTECODE": "1"})
    return ToolResult(rc == 0, out.strip() or "(no output)", mutated=False)


def git_log(a, ctx):
    args = ["git", "log", "--oneline", f"-n{min(int(a.get('n', 5)), 15)}"] + (["--", a["path"]] if a.get("path") else [])
    rc, out = run(args, ctx.cfg.repo, 20)
    return ToolResult(rc == 0, out.strip() or "no history")


def _edit_result(r: dict, title: str) -> ToolResult:
    ran = " ".join(f"{v.name}{'✗' if v.failed else '✓'}{'(skip)' if v.skipped else ''}" for v in r["verdicts"])
    if r["ok"]:
        return ToolResult(True, f"VERIFIED and committed ({r['lines']} changed lines in {r['files']}). checks: {ran}",
                          [(f"edited {', '.join(r['files'])} — {title} (verified)", r["files"])],
                          display=f"VERIFIED and committed ({r['lines']} changed lines in {r['files']}). checks: {ran}\n{r['diff']}", mutated=True)
    bad = [v for v in r["verdicts"] if v.failed]
    detail = "\n".join(f"[{v.name}] {v.summary}" + (f"\n{v.detail}" if v.detail else "") for v in bad)
    return ToolResult(False, f"REJECTED and rolled back. checks: {ran}\n{detail}", mutated=False)


def edit(a, ctx):
    if ctx.perms and ctx.perms.mode == "plan":
        return ToolResult(False, "plan mode is read-only: describe the change you would make instead of calling edit")
    try:
        edits = [Edit(str(e["file"]).strip().lstrip("./"), str(e["search"]), str(e["replace"])) for e in a["edits"]]
    except (KeyError, TypeError) as e:
        return ToolResult(False, f"each edit needs file/search/replace ({e})")
    title = str(a.get("title", "agent edit"))[:80]
    return _edit_result(ctx.ws.try_edits(edits, title=title), title)


def write_file(a, ctx):
    if ctx.perms and ctx.perms.mode == "plan":
        return ToolResult(False, "plan mode is read-only: describe the file you would write instead of calling write_file")
    rel = str(a["path"]).strip().lstrip("./")
    p = ctx.ws.sb.path / rel
    tf = read_tf(p) if p.exists() else None          # any encoding; apply_edits writes it back in the same one
    old = tf.text if tf else None
    content = str(a["content"])
    ed = Edit(rel, "", content) if old is None else Edit(rel, old, content)
    if old is not None and not old.strip():
        put_text(p, "")
        ed = Edit(rel, "", content)
    title = str(a.get("title", f"write {rel}"))[:80]
    return _edit_result(ctx.ws.try_edits([ed], title=title), title)


def list_dir(a, ctx):
    root = ctx.ws.sb.path
    base = (root / str(a.get("path", "."))).resolve()
    if root.resolve() not in base.parents and base != root.resolve() or not base.is_dir():
        return ToolResult(False, f"{a.get('path', '.')} is not a directory inside the repository")
    depth, lines = max(1, min(int(a.get("depth", 2)), 6)), []

    def walk(d: Path, level: int):
        for e in sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name)):
            if e.name in SKIP_DIRS or e.name.endswith(".egg-info"):
                continue
            lines.append("  " * level + e.name + ("/" if e.is_dir() else ""))
            if e.is_dir() and level + 1 < depth and len(lines) < 400:
                walk(e, level + 1)
    walk(base, 0)
    return ToolResult(True, "\n".join(lines[:400]) + ("\n…(400 entries shown; list a subdirectory)" if len(lines) > 400 else "") or "(empty)")


def find_files(a, ctx):
    root, pat, hits = ctx.ws.sb.path, str(a["pattern"]), []
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        for f in fn:
            rel = (Path(dp) / f).relative_to(root).as_posix()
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
    res = run_shell(cmd, cwd, timeout, env={"PYTHONPATH": str(cwd)}, on_line=(lambda l: ctx.emit("output", {"line": l})) if live else None)
    ro = is_readonly(cmd, where)
    note, ok_all = "", res.rc == 0
    if not ro and where == "sandbox":
        r = ctx.ws.adopt_changes(f"shell: {cmd[:60]}")
        if not r["noop"]:
            if r["ok"]:
                note = f"\n[sandbox] {len(r['files'])} file(s) changed by the command — VERIFIED and committed: {', '.join(r['files'])}\n{r['diff']}"
            else:
                bad = "; ".join(f"[{v.name}] {v.summary}" for v in r["verdicts"] if v.failed)
                note, ok_all = f"\n[sandbox] the command's file changes FAILED verification and were rolled back: {bad}", False
    elif not ro and where == "repo":
        ctx.ws.repo_dirty = True
        note = "\n[repo] ran in your REAL working tree; the sandbox is now out of date (the user can /sync)."
    out = f"exit {res.rc} · {res.secs:.1f}s · {where}\n{res.output}{note}"
    return ToolResult(ok_all, out, [(f"`{cmd}` exited {res.rc} ({where})", [])] if res.rc == 0 and not ro else [],
                      display=out, mutated=(not ro), streamed=live and bool(res.output))


def ask_user(a, ctx):
    if ctx.ask is None:
        return ToolResult(False, "no interactive user is attached; make a reasonable assumption, state it, and continue")
    ans = ctx.ask(str(a["question"]), [str(x) for x in (a.get("options") or [])])
    return ToolResult(True, f"user answered: {ans}" if ans else "the user gave no answer; make a reasonable assumption and continue", mutated=False)


PAGE_CHARS = 2400


def recall_step(a, ctx):
    rec = ctx.session.step(int(a["n"])) if ctx.session else None
    if rec is None:
        return ToolResult(False, f"no stored step {a['n']}")
    body = rec["display"] or rec["obs"]
    ev = getattr(ctx.ws, "evidence", None)
    if rec.get("ev") and ev is not None:                      # compacted step: the original lives in the evidence store
        e = ev.get(rec["ev"])
        body = e["text"] if e else body
    head = f"# step {rec['n']}: {rec['tool']}({json.dumps(rec['args'], ensure_ascii=False)}) {'ok' if rec['ok'] else 'FAILED'}\n"
    pages = max(1, -(-len(body) // PAGE_CHARS))
    part = int(a.get("part", 0) or 0)
    if pages == 1 or (part == 0 and len(body) <= PAGE_CHARS * 2):      # short enough: everything at once
        return ToolResult(True, head + body)
    part = max(1, part)
    if part > pages:
        return ToolResult(False, f"step {rec['n']} output has only {pages} page(s)")
    chunk = body[(part - 1) * PAGE_CHARS: part * PAGE_CHARS]
    nxt = f"\n[page {part} of {pages}; recall_step(n={rec['n']}, part={part + 1}) for the next page]" if part < pages else f"\n[page {part} of {pages}: end]"
    return ToolResult(True, head + chunk + nxt)


def tool_help(a, ctx):
    name = str(a["tool"]).strip()
    reg = default_registry()
    if name not in reg.tools:
        return ToolResult(False, f"unknown tool {name!r}; tools: {', '.join(reg.names())}", mutated=False)
    return ToolResult(True, ctx.ws.toolbook.help(name, reg.tools[name]), mutated=False)


def remember(a, ctx):
    return ToolResult(True, f"saved note #{ctx.mem.semantic.add(a['note'])}")


def recall(a, ctx):
    notes = ctx.mem.semantic.recall(a["query"], 4)
    return ToolResult(True, "\n".join(f"- {n}" for n in notes) or "no matching notes")


def spec_check(a, ctx):
    sf = ctx.ws.con.spec_files[0] if ctx.ws.con.spec_files else "README.md"
    rep = check_readme(ctx.ws.index, ctx.ws.graph, ctx.ws.sb.path / sf)
    return ToolResult(True, "\n".join(f"[{f.severity}] {f.message}" for f in rep.findings[:10]) or "no drift found")


S, I, A, O = "string", "integer", "array", "object"
T = Tool
BUILTIN = [
    T("search_code", "hybrid search over symbols (names, docs, params)", {"query": (S, True, "keywords"), "k": (I, False, "max results"), "tests": ("boolean", False, "include tests")}, search_code),
    T("read_symbol", "full source of ONE function/class/method. Argument is a symbol id like pkg/core.py::Calculator.total or a bare name; NOT a module or import path. Long symbols come in parts (part=N)", {"symbol": (S, True, "symbol reference"), "part": (I, False, "page of a long symbol, default 1")}, read_symbol),
    T("list_symbols", "list VALID symbol ids, optionally under a directory/file path or matching a query. Use it when unsure how a symbol is spelled", {"path": (S, False, "dir or file prefix"), "query": (S, False, "keywords"), "limit": (I, False, "max ids, default 60")}, list_symbols),
    T("read_file", "numbered lines of a file", {"path": (S, True, "relative path"), "start": (I, False, "first line"), "end": (I, False, "last line")}, read_file),
    T("grep", "regex search across repo text files", {"pattern": (S, True, "python regex"), "glob": (S, False, "path glob, default *.py")}, grep),
    T("find_callers", "who references this symbol (static)", {"symbol": (S, True, "symbol")}, _rel("callers")),
    T("find_callees", "what this symbol references (static)", {"symbol": (S, True, "symbol")}, _rel("callees")),
    T("impact", "dependents and impacted test files for a symbol", {"symbol": (S, True, "symbol"), "depth": (I, False, "hops")}, impact),
    T("reach", "is this symbol production-reachable, test-only or unreachable", {"symbol": (S, True, "symbol")}, reach),
    T("repo_map", "ranked skeleton of the repo, optionally focused on a symbol", {"focus": (S, False, "symbol"), "budget": (I, False, "tokens, default 700, max 3000")}, repo_map),
    T("overview", "global view: graph communities relevant to a question", {"question": (S, True, "question")}, overview),
    T("retrieve", "structured RAG: typed retrieval plan -> symbol cards", {"symbols": (A, False, "exact identifiers"), "queries": (A, False, "keyword queries"), "expand": (A, False, "[{symbol, rel: callers|callees|tests|siblings}]")}, retrieve),
    T("list_dir", "directory tree", {"path": (S, False, "relative dir, default ."), "depth": (I, False, "levels, default 2")}, list_dir),
    T("find_files", "find files by glob or name fragment", {"pattern": (S, True, "e.g. *.yaml or evoformer")}, find_files),
    T("run_tests", "run pytest on paths inside the sandbox", {"paths": (A, False, "test files/dirs"), "k": (S, False, "pytest -k expression")}, run_tests, readonly=False),
    T("python_eval", "run a python snippet in the sandbox (probe behavior, shapes, values)", {"code": (S, True, "python source")}, python_eval, readonly=False),
    T("shell", "run a shell command (like a terminal). where=sandbox (default, disposable copy) or repo (your real tree). Read-only commands run freely; others need the user's approval; file changes in the sandbox are verified or rolled back",
      {"command": (S, True, "shell command line"), "where": (S, False, "sandbox|repo"), "timeout": (I, False, "seconds, default 120")}, shell, readonly=False),
    T("git_log", "recent commits for the repo or a path", {"path": (S, False, "path"), "n": (I, False, "count")}, git_log),
    T("edit", "apply search/replace edits; auto-verified (syntax/scope/lint/graph/tests/contracts), committed or rolled back",
      {"edits": (A, True, "[{file, search, replace}]"), "title": (S, False, "short description")}, edit, readonly=False),
    T("write_file", "create or overwrite a whole file in the sandbox; verified like edit (use edit for small changes)",
      {"path": (S, True, "relative path"), "content": (S, True, "full file content"), "title": (S, False, "short description")}, write_file, readonly=False),
    T("ask_user", "ask the human a clarifying question and wait for the answer", {"question": (S, True, "the question"), "options": (A, False, "optional choices")}, ask_user, local_only=True),
    T("recall_step", "full, untruncated output of an earlier step in this session (long outputs come in pages: part=N)", {"n": (I, True, "step number"), "part": (I, False, "page, default 1")}, recall_step, local_only=True),
    T("tool_help", "how to call a tool: signature, example, arguments that worked on this repo, known pitfalls", {"tool": (S, True, "tool name")}, tool_help),
    T("remember", "save a durable project note", {"note": (S, True, "text")}, remember, readonly=False),
    T("recall", "search saved project notes", {"query": (S, True, "keywords")}, recall),
    T("spec_check", "check README snippets/claims against the code", {}, spec_check),
]


def default_registry() -> Registry:
    return Registry(BUILTIN)
