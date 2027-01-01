from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import urllib.request
from pathlib import Path

from .index.graph import CodeGraph
from .index.repomap import render_repo_map
from .index.spec import check_readme
from .index.store import Index, index_counts
from .llm.client import OllamaLLM
from .memory.constitution import Constitution
from .retrieval.hybrid import Searcher
from .utilities.config import HarnessConfig
from .utilities.textio import read_patch, setup_stdio, write_json

PROFILES = Path(__file__).resolve().parent / "profiles"
_WEB_CHECK_DOCS_URL = "https://docs.python.org/3/"
_WEB_CHECK_404_URL = "https://httpbin.org/status/404"
_WEB_CHECK_REDIRECT_URL = "https://httpbin.org/redirect/1"
_WEB_CHECK_ROBOTS_URL = "https://docs.python.org/robots.txt"


def _load(args):
    cfg = HarnessConfig.load(args.repo, model=getattr(args, "model", None))
    con = Constitution.load(cfg.repo)
    idx = Index(
        cfg.repo,
        cfg.state_dir / "index.db",
        con.ignore,
        sensitive_excludes=con.sensitive_excludes,
    )
    st = idx.update()
    return cfg, con, idx, CodeGraph(idx), st


def cmd_init(a):
    cfg = HarnessConfig.load(a.repo)
    d = cfg.state_dir
    write_json(
        d / "config.json",
        {
            "model": cfg.model,
            "num_ctx": cfg.num_ctx,
            "pack_budget": cfg.pack_budget,
            "n_samples": cfg.n_samples,
            "max_repairs": cfg.max_repairs,
        },
        indent=2,
    )
    prof = PROFILES / a.profile if a.profile else None
    if prof and prof.exists():
        shutil.copy(prof / "constitution.json", d / "constitution.json")
        (d / "contracts").mkdir(exist_ok=True)
        for f in (prof / "contracts").glob("*.py"):
            shutil.copy(f, d / "contracts" / f.name)
        print(f"initialised {d} with profile '{a.profile}'")
    else:
        Constitution().save(cfg.repo)
        print(f"initialised {d} (empty constitution; edit {d / 'constitution.json'})")
    _ignore_state_dir(cfg)


def _ignore_state_dir(cfg):
    """Make sure the target repository's .gitignore ignores the state directory (sandboxes, sessions, caches)."""
    repo, name = Path(cfg.repo), Path(cfg.state_dir).name
    gi = repo / ".gitignore"
    entry = f"{name}/"
    try:
        lines = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    except (OSError, UnicodeDecodeError) as exc:
        print(f"warning: could not read {gi} ({exc}); add '{entry}' to it yourself")
        return
    if any(
        ln.strip().strip("/") == name or ln.strip() in (f"/{entry}", f"/{name}")
        for ln in lines
    ):
        return
    try:
        with gi.open("a", encoding="utf-8", newline="") as fh:
            prefix = "" if not lines or gi.read_bytes().endswith(b"\n") else "\n"
            fh.write(f"{prefix}# NSOH state (sandboxes, sessions, caches)\n{entry}\n")
        print(f"added '{entry}' to {gi}")
    except OSError as exc:
        print(f"warning: could not update {gi} ({exc}); add '{entry}' to it yourself")


def cmd_index(a):
    _, _, _, g, st = _load(a)
    files, symbols = index_counts(st)
    print(
        f"{files} files, {symbols} symbols, {sum(len(v) for v in g.out.values())} edges, reindexed {st['reindexed']}"
    )
    for e in st["parse_errors"][:10]:
        print("  parse error:", e)


def cmd_map(a):
    cfg, _, idx, g, _ = _load(a)
    focus = [h.id for f in (a.focus or []) for h in idx.find(f)[:1]]
    print(render_repo_map(g, a.budget, focus))


def cmd_find(a):
    cfg, _, idx, g, _ = _load(a)
    for sid, sc in Searcher(idx).query(" ".join(a.query), a.k, include_tests=a.tests):
        s = idx.symbols[sid]
        print(f"{sc:.4f}  {sid}\n         {s.signature[:100]}")


def cmd_reach(a):
    _, con, idx, g, _ = _load(a)
    rows = g.reach_report(a.name, con.entry_points)
    if not rows:
        print("no such symbol")
    for r in rows:
        print(f"{r['symbol']}: {r['status']}")
        if r["path"]:
            print(
                "   path: "
                + "  ->  ".join(
                    p.split("::")[-1] if i else p for i, p in enumerate(r["path"])
                )
            )
        elif r["callers"]:
            print("   referenced by: " + ", ".join(r["callers"][:5]))


def cmd_dead(a):
    _, con, idx, g, _ = _load(a)
    rows = g.dead_code(con.entry_points, a.min_lines)
    for kind, s in rows[: a.limit]:
        print(
            f"{kind:11} {s.file}:{s.lineno}  {s.signature[:80]}  ({s.end_lineno - s.lineno + 1} lines)"
        )
    print(
        f"-- {len(rows)} candidates (heuristic: dynamic dispatch / getattr / registries are invisible to static analysis)"
    )


def cmd_impact(a):
    _, _, idx, g, _ = _load(a)
    hit = idx.find(a.symbol)
    if not hit:
        return print("no such symbol")
    imp = sorted(g.impact([hit[0].id], a.depth) - {hit[0].id})
    tests = g.tests_for([hit[0].id])
    print(f"{hit[0].id}: {len(imp)} dependents; impacted test files: {tests[:8]}")
    for i in imp[:20]:
        print("  ", i)


def cmd_spec(a):
    cfg, con, idx, g, _ = _load(a)
    bad = 0
    for sf in con.spec_files:
        rep = check_readme(idx, g, cfg.repo / sf)
        for f in rep.findings:
            print(f"[{f.severity}] {f.kind}: {f.message}")
            bad += f.severity == "error"
        if a.claims:
            for c in rep.claims:
                print("claim:", c)
    print(f"-- {bad} spec error(s)")
    sys.exit(1 if bad else 0)


def cmd_summarize(a):
    from .index.summaries import Summarizer

    cfg, _, idx, _, _ = _load(a)
    summ = Summarizer(
        idx,
        OllamaLLM(cfg.model, cfg.ollama_url, cfg.num_ctx),
        cfg.state_dir / "summaries.db",
    )
    try:
        n = summ.build(a.limit)
    finally:
        summ.close()
    print(f"summarized {n} files")


def cmd_doctor(a):
    cfg = HarnessConfig.load(a.repo, model=getattr(a, "model", None))
    ok = lambda b: "ok " if b else "MISSING"
    (
        print(ok(shutil.which("git")), "git"),
        print(ok(shutil.which("ruff")), "ruff (optional lint verifier)"),
    )
    try:
        import pytest  # noqa: F401

        print(ok(True), "pytest")
    except Exception:
        print(ok(False), "pytest")
    try:
        tags = json.loads(
            urllib.request.urlopen(cfg.ollama_url + "/api/tags", timeout=5).read()
        )
        names = [m["name"] for m in tags.get("models", [])]
        print(ok(True), f"ollama @ {cfg.ollama_url}")
        print(
            ok(
                any(
                    n.split(":")[0] == cfg.model.split(":")[0]
                    and (":" not in cfg.model or n == cfg.model)
                    for n in names
                )
            ),
            f"model {cfg.model} (have: {names[:6]})",
        )
    except Exception as e:
        print(ok(False), f"ollama @ {cfg.ollama_url}: {e}")


def cmd_baseline(a):
    """Run the test suite once; record currently-failing node ids as tolerated `known_failures`."""
    from .utilities.util import run
    from .verify.traceback import failed_ids

    cfg = HarnessConfig.load(a.repo)
    con = Constitution.load(cfg.repo)
    rc, out = run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-header",
            "-p",
            "no:cacheprovider",
            "-rfE",
            *a.paths,
        ],
        cfg.repo,
        cfg.test_timeout,
        env={"PYTHONPATH": str(cfg.repo)},
    )
    ids = failed_ids(out)
    con.known_failures = sorted(set(con.known_failures) | set(ids))
    con.save(cfg.repo)
    print(
        f"pytest rc={rc}; recorded {len(ids)} known failure(s) in .nsoh/constitution.json"
    )
    for i in ids[:15]:
        print("  ", i)


def _llm(cfg, tel=None):
    return OllamaLLM(
        cfg.model, cfg.ollama_url, cfg.num_ctx, cfg.embed_model, telemetry=tel
    )


EXIT_WEAK = 4  # `nsoh run`: patch accepted, but no tests or contracts passed (weak verification)


def cmd_run(a):
    from .orchestrator.machine import Orchestrator
    from .utilities.telemetry import Telemetry

    cfg = HarnessConfig.load(
        a.repo,
        model=a.model,
        n_samples=a.samples,
        num_ctx=a.num_ctx or None,
        pack_budget=a.budget,
    )
    tel = Telemetry(
        listener=lambda s: print(f"      \x1b[90m⏱ {s.line()}\x1b[0m", flush=True)
    )
    rep = Orchestrator(cfg, _llm(cfg, tel)).run(" ".join(a.goal), apply=a.apply)
    print("\n" + rep.to_markdown() + "\n\n" + tel.render())
    sys.exit(2 if not rep.ok else EXIT_WEAK if rep.strength == "weak" else 0)


def _spec(x: str) -> str:
    import re

    return x if re.match(r"^(shell|write)(\(.*\))?$", x) else f"shell({x})"


def cmd_chat(a):
    from .core.repl import Repl
    from .core.session import Session
    from .utilities.permissions import Permissions
    from .utilities.telemetry import Telemetry
    from .web.policy import set_web_access_enabled

    cfg = HarnessConfig.load(a.repo, model=a.model, num_ctx=a.num_ctx or None)
    if getattr(a, "web", False):
        set_web_access_enabled(cfg, True)
    if getattr(a, "max_steps", 0):
        cfg.max_steps = a.max_steps
    tel = Telemetry()
    sess = (
        Session.resolve(cfg.state_dir, None)
        if getattr(a, "cont", False)
        else (
            Session.resolve(cfg.state_dir, a.resume)
            if getattr(a, "resume", None)
            else None
        )
    )
    if (getattr(a, "cont", False) or getattr(a, "resume", None)) and sess is None:
        print("no saved session to resume; starting a new one")
    mode = (
        "auto"
        if getattr(a, "allow_all_tools", False)
        else "plan"
        if getattr(a, "plan", False)
        else "ask"
    )
    perms = Permissions(
        cfg.permissions_path,
        mode=mode,
        allow=[_spec(x) for x in (getattr(a, "allow_tool", None) or [])],
        deny=[_spec(x) for x in (getattr(a, "deny_tool", None) or [])],
    )
    color = (
        False if (getattr(a, "no_color", False) or os.environ.get("NO_COLOR")) else None
    )
    Repl(cfg, _llm(cfg, tel), tel, session=sess, perms=perms, color=color).start(
        warm=not getattr(a, "no_warm", False)
    )


def cmd_runs(a):
    from .patches import PatchStore

    st = PatchStore(HarnessConfig.load(a.repo))
    runs = st.runs()
    for i, e in enumerate(runs, 1):
        print(f"{i:>2}  {e.line()}")
    if not runs:
        print("no verified /run patches yet")


def cmd_apply_run(a):
    from .patches import PatchStore, resolve_ref

    st = PatchStore(HarnessConfig.load(a.repo))
    runs = st.runs()
    ref = a.id
    if not ref:
        e, why = (runs[0] if runs else None), "no verified runs yet"
    else:
        e, why = resolve_ref(
            runs, ref
        )  # exact id, then list number, then a unique prefix
    if not e:
        return print(f"{why}; `nsoh runs` lists them") or sys.exit(1)
    if a.diff:
        return print(e.patch)
    if e.applied:
        return print(f"{e.id} was already applied to your repo")
    ok, msg = st.check(e)
    if not ok:
        print(f"cannot apply {e.id} cleanly:\n{msg}")
        sys.exit(1)
    if a.check:
        return print(
            f"{e.id} applies cleanly ({e.counts[0]} added / {e.counts[1]} removed lines in {', '.join(e.files)})"
        )
    ok, msg = st.apply(e)
    print(msg)
    sys.exit(0 if ok else 1)


def cmd_learn(a):
    from .core.learn import learn
    from .memory.manager import MemoryManager

    cfg = HarnessConfig.load(a.repo)
    r = learn(cfg, MemoryManager(cfg), a.sessions)
    print(
        f"learned from {r['sessions']} new session(s): {r['calls']} tool calls replayed, {r['skills']} recipe(s) distilled, {r['notes']} lesson note(s) saved"
    )
    for tool, n, sig, tip in r["pitfalls"][:12]:
        print(f"  pitfall {tool} ({n}x): {sig[:70]}" + (f"  ->  {tip}" if tip else ""))
    print("the playbook is injected into every agent prompt; `/playbook` shows it")


def cmd_demo(a):
    from .demo import run_demo

    run_demo(fast=a.fast, color=True if a.color else None)


def cmd_rpc(a):
    from .rpc import RpcServer
    from .utilities.telemetry import Telemetry

    cfg = HarnessConfig.load(a.repo, model=a.model, num_ctx=a.num_ctx or None)
    tel = Telemetry()
    RpcServer(cfg, _llm(cfg, tel), tel).serve()


def cmd_mcp(a):
    from .mcp_server import McpServer

    cfg = HarnessConfig.load(a.repo, model=a.model, num_ctx=a.num_ctx or None)
    McpServer(
        cfg, None if a.tools_only else _llm(cfg)
    ).serve()  # serve() always closes its workspace


def cmd_clean(a):
    from .patching.sandbox import sweep_stale_sandboxes

    cfg = HarnessConfig.load(a.repo)
    removed = sweep_stale_sandboxes(cfg.state_dir, include_unowned=True)
    for name in removed:
        print(f"removed sandbox {name}")
    print(
        f"{len(removed)} leftover sandbox(es) removed from {cfg.state_dir / 'sandboxes'}"
        + ("" if removed else " (nothing to clean)")
    )


def cmd_models(a):
    from .core.models import ModelManager

    cfg = HarnessConfig.load(a.repo, model=a.model)
    mm = ModelManager(cfg.ollama_url)

    def fail(msg: str):
        print(f"nsoh models {a.action}: {msg}", file=sys.stderr)
        sys.exit(1)

    if a.action == "list":
        models, err = mm.list_models()
        if err:
            fail(err)
        if not models:
            print(f"no models installed on {mm.url}")
        for m in models:
            print(f"{m.get('name', '?'):<28} {m.get('size', 0) / 1e9:5.1f} GB")
    elif a.action == "pull":
        ok = mm.pull(
            a.name or cfg.model,
            lambda ev: print("\r" + ev.get("status", "").ljust(50), end="", flush=True),
        )
        print()
        if not ok:
            fail(f"pull failed: {mm.last_error or 'unknown error'}")
    elif a.action == "load":
        res = mm.ensure(a.name or cfg.model, cfg.num_ctx, auto_pull=a.pull)
        print(json.dumps(res, indent=2, default=str))
        if not res.get("ready"):
            fail(res.get("error") or "model is not ready")
    elif a.action == "unload":
        if not mm.reachable():
            fail(f"Ollama not reachable at {mm.url}. Start it with `ollama serve`.")
        if not mm.unload(a.name or cfg.model):
            fail(f"unload failed: {mm.last_error or 'unknown error'}")
        print("unloaded")
    elif a.action == "info":
        info = mm.show(a.name or cfg.model)
        print(json.dumps(info, indent=2))
        if info.get("error"):
            fail(info["error"])


def cmd_web_check(a):
    from time import perf_counter

    from .web import net as web_net
    from .web import search as web_search

    cfg = HarnessConfig.load(a.repo)
    failures = 0

    def check(label, run):
        nonlocal failures
        started = perf_counter()
        try:
            passed, detail = run()
        except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
            passed, detail = False, f"{type(exc).__name__}: {exc}"
        elapsed = perf_counter() - started
        status = "PASS" if passed else "FAIL"
        print(f"[{status}] {label} ({elapsed:.2f}s): {detail}")
        failures += not passed

    def search_check(source):
        def run():
            results = web_search.search(
                "NSOH web access check", source=source, config=cfg, k=1
            )
            return bool(results), f"{len(results)} result(s)"

        return run

    for source in (
        "auto",
        "web",
        "wikipedia",
        "arxiv",
        "pypi",
        "github",
        "stackoverflow",
    ):
        check(f"search source={source}", search_check(source))

    policy = {"respect_robots": True}

    def fetch_check(label, url, validate):
        def run():
            fetched = web_net.safe_fetch(url, policy)
            return validate(fetched), f"HTTP {fetched.status}; final URL {fetched.url}"

        check(label, run)

    fetch_check(
        "docs page",
        _WEB_CHECK_DOCS_URL,
        lambda fetched: fetched.status == 200 and bool(fetched.body),
    )
    fetch_check(
        "404 response", _WEB_CHECK_404_URL, lambda fetched: fetched.status == 404
    )
    fetch_check(
        "redirect",
        _WEB_CHECK_REDIRECT_URL,
        lambda fetched: (
            fetched.status == 200 and fetched.url != _WEB_CHECK_REDIRECT_URL
        ),
    )
    fetch_check(
        "robots check",
        _WEB_CHECK_ROBOTS_URL,
        lambda fetched: (
            fetched.status == 200 and "user-agent:" in fetched.text.casefold()
        ),
    )
    sys.exit(1 if failures else 0)


def cmd_gate(a):
    from .zenith import CodexEngine

    r = CodexEngine(a.repo).gate(read_patch(a.patch))
    print(json.dumps(r, indent=2))
    sys.exit(0 if r["approved"] else 3)


def main(argv=None):
    setup_stdio()  # never crash on output encoding (Windows cp1252 consoles/pipes), whatever the repo contains
    p = argparse.ArgumentParser(
        prog="nsoh", description="Dynamic Neuro-Symbolic Orchestration Harness"
    )
    from . import __version__

    p.add_argument("--version", action="version", version=f"nsoh {__version__}")
    p.add_argument("--repo", default=".", help="repository root (default: cwd)")
    p.add_argument("--model", default=None)
    p.add_argument(
        "--num-ctx", type=int, default=0, help="context window to plan against"
    )
    p.add_argument(
        "-c",
        "--continue",
        dest="cont",
        action="store_true",
        help="continue the most recent chat session",
    )
    p.add_argument(
        "--resume",
        nargs="?",
        const="last",
        default=None,
        metavar="ID",
        help="resume a saved session (id, prefix or list number)",
    )
    p.add_argument(
        "--allow-all-tools",
        "--yolo",
        dest="allow_all_tools",
        action="store_true",
        help="never ask before running shell commands",
    )
    p.add_argument(
        "--allow-tool",
        action="append",
        metavar="SPEC",
        help="e.g. 'shell(git)' or pytest; repeatable",
    )
    p.add_argument(
        "--deny-tool",
        action="append",
        metavar="SPEC",
        help="e.g. 'shell(rm)'; repeatable",
    )
    p.add_argument("--plan", action="store_true", help="start in read-only plan mode")
    p.add_argument("--no-color", action="store_true")
    p.add_argument(
        "--max-steps", type=int, default=0, help="model turns per message (default 40)"
    )
    p.add_argument("--web", action="store_true", help="enable web access for this user")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("init")
    s.add_argument("--profile", default=None, help="e.g. chimera")
    s.set_defaults(f=cmd_init)
    s = sub.add_parser("index")
    s.set_defaults(f=cmd_index)
    s = sub.add_parser("map")
    s.add_argument("--budget", type=int, default=1500)
    s.add_argument("--focus", nargs="*")
    s.set_defaults(f=cmd_map)
    s = sub.add_parser("find")
    s.add_argument("query", nargs="+")
    s.add_argument("-k", type=int, default=8)
    s.add_argument("--tests", action="store_true")
    s.set_defaults(f=cmd_find)
    s = sub.add_parser("reach")
    s.add_argument("name")
    s.set_defaults(f=cmd_reach)
    s = sub.add_parser("dead")
    s.add_argument("--min-lines", type=int, default=15)
    s.add_argument("--limit", type=int, default=40)
    s.set_defaults(f=cmd_dead)
    s = sub.add_parser("impact")
    s.add_argument("symbol")
    s.add_argument("--depth", type=int, default=3)
    s.set_defaults(f=cmd_impact)
    s = sub.add_parser("spec-diff")
    s.add_argument("--claims", action="store_true")
    s.set_defaults(f=cmd_spec)
    s = sub.add_parser("summarize")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(f=cmd_summarize)
    s = sub.add_parser("doctor")
    s.set_defaults(f=cmd_doctor)
    s = sub.add_parser("baseline")
    s.add_argument("paths", nargs="*", default=["tests"])
    s.set_defaults(f=cmd_baseline)
    s = sub.add_parser("chat", help="interactive terminal agent (default)")
    s.add_argument("--no-warm", action="store_true")
    s.set_defaults(f=cmd_chat)
    s = sub.add_parser("runs", help="list verified /run patches")
    s.set_defaults(f=cmd_runs)
    s = sub.add_parser("apply-run", help="apply a verified /run patch to your repo")
    s.add_argument("id", nargs="?")
    s.add_argument("--diff", action="store_true")
    s.add_argument("--check", action="store_true")
    s.set_defaults(f=cmd_apply_run)
    s = sub.add_parser(
        "demo", help="show the terminal UI with a scripted model (no Ollama needed)"
    )
    s.add_argument("--fast", action="store_true")
    s.add_argument("--color", action="store_true")
    s.set_defaults(f=cmd_demo)
    s = sub.add_parser(
        "learn", help="mine past sessions into the tool playbook, recipes and lessons"
    )
    s.add_argument("--sessions", type=int, default=50)
    s.set_defaults(f=cmd_learn)
    s = sub.add_parser("rpc", help="JSON-lines server for the VS Code extension")
    s.set_defaults(f=cmd_rpc)
    s = sub.add_parser(
        "mcp", help="MCP stdio server (VS Code Copilot / Claude Code / Continue)"
    )
    s.add_argument(
        "--tools-only",
        action="store_true",
        help="expose structural tools only, no model-backed nsoh_ask",
    )
    s.set_defaults(f=cmd_mcp)
    s = sub.add_parser(
        "clean",
        help="remove sandboxes left behind by NSOH processes that no longer run",
    )
    s.set_defaults(f=cmd_clean)
    s = sub.add_parser("models")
    s.add_argument("action", choices=["list", "pull", "load", "unload", "info"])
    s.add_argument("name", nargs="?")
    s.add_argument("--pull", action="store_true")
    s.set_defaults(f=cmd_models)
    s = sub.add_parser(
        "web-check", help="check configured web search and fetch connectivity"
    )
    s.set_defaults(f=cmd_web_check)
    s = sub.add_parser("run")
    s.add_argument("goal", nargs="+")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--samples", type=int, default=None)
    s.add_argument("--budget", type=int, default=None)
    s.set_defaults(f=cmd_run)
    s = sub.add_parser("gate")
    s.add_argument("patch")
    s.set_defaults(f=cmd_gate)
    a = p.parse_args(argv)
    if not getattr(a, "f", None):
        a.cmd, a.no_warm, a.f = "chat", False, cmd_chat
    from .utilities.textio import JSONFileError

    try:
        a.f(a)
    except (
        JSONFileError
    ) as e:  # malformed constitution/config/state file: say which one and where
        print(f"nsoh: error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
