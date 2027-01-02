"""Interactive terminal environment: continuing agent session, live UI, shell access, slash commands."""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

from .. import __version__
from ..memory.manager import MemoryManager
from ..patches import PatchStore, resolve_ref
from ..tools.builtin import default_registry
from ..tools.registry import ToolContext
from ..utilities.permissions import Permissions, is_readonly
from ..utilities.shell import run_shell
from ..utilities.telemetry import Telemetry, context_window, fmt_k, model_state
from ..utilities.textio import SafeOut, child_env, read_text, write_text
from ..index.store import index_counts
from .agent import AgentLoop
from .models import ModelManager
from .session import Session
from .ui import TIPS, Ui, sanitize
from .workspace import Workspace

HELP = """\
Just type to talk to the agent — it remembers earlier messages, what it learned, and its reasoning graph.
  !<cmd>             run a shell command in your repo (e.g. !git status, !pytest -x); output streams live
  @file[:a-b]        attach a file (or line range) to your message          end a line with \\ to continue it
  /mode ask|auto|plan   ask = approve non-read-only shell commands · auto = never ask · plan = agent is read-only
  /allow <spec>  /deny <spec>  /permissions     specs: shell · shell(git push) · shell(pytest:*) · write
  /steps <n>         turns per message (the agent asks before stopping at the limit)
  /sessions         list resumable conversations
  /resume [id|n]    interactive picker or switch directly by ID/number; /switch is an alias
  /new  /clear      start a fresh conversation; /compact  /share [file]  /expand <step> (full output)
  /diff [id]  /apply [id]  /undo  /patches      verified patches from the agent AND from /run, in one place
  /run <goal>        full pipeline (plan→verify→patch); the verified patch is registered for /diff and /apply
  /run-history  /run-diff <id>  /run-apply <id>
  /sync              rebuild the sandbox from your real repo        /cwd   where things live
  /status  /metrics  /ctx (cumulative session tokens + last-call window)  /tools  /graph  /facts  /memory
  /forget  /remember <note>  /notes
  /playbook  /evidence <id> [page]  /symbols [path] [query]  /learn   what the harness has learned / the immutable evidence store
  /find <q>  /map [sym]  /reach <sym>  /impact <sym>  /focus <file[:a-b]>  /chat <msg>
  /model <n>  /models  /load  /unload  /pull <n>  /set <key> <val>
  /tune [temperature <0..2>] [ctx <tokens>]  /web [on|off|status]  /tips  /clear  /help  /quit"""


class Repl:
    def __init__(self, cfg, llm, tel: Telemetry, out=None, inp=None, color=None, workspace=None, session=None, perms=None, live=None):
        self.cfg, self.llm, self.tel = cfg, llm, tel
        self.out, self.inp = SafeOut(out or sys.stdout), inp or input
        self.color = (hasattr(self.out, "isatty") and self.out.isatty()) if color is None else color
        self.ui = Ui(self.out, self.color, live)
        self.models = ModelManager(cfg.ollama_url)
        self.ws, self.mem, self.reg = workspace, MemoryManager(cfg), default_registry()
        self._time_web_tools()
        self.session = session or Session.new(cfg.state_dir)
        self.tel.bind_session(self.session)
        self.perms = perms or Permissions(cfg.permissions_path)        # user-level, never the repo's own .nsoh
        self.perms.ask = self._confirm
        self.agent: AgentLoop | None = None
        self.editor = ""
        self.running = True
        self.tel.listener = self.ui.timing

    # ---------------------------------------------------------------- tiny helpers
    def c(self, code: str, text: str) -> str:
        return self.ui.c(code, text)

    def p(self, text: str = ""):
        self.ui.p(text)

    def bar(self, pct: float, width: int = 20) -> str:
        n = max(0, min(width, round(pct / 100 * width)))
        col = "32" if pct < 60 else ("33" if pct < 85 else "31")
        return self.c(col, "█" * n) + self.c("90", "░" * (width - n))

    def _state(self) -> dict | None:
        return model_state(str(self.cfg.ollama_url), str(self.llm.model)) if hasattr(self.llm, "url") else None

    def store(self) -> PatchStore:
        return PatchStore(self.cfg, self.ws)

    def footer(self):
        self.ui.hr()
        self.p(self.tel.statusline(self._state(), self.color) + self.c("90", f" │ {self.perms.mode} │ {len(self.session.steps)} steps in session"))

    # ---------------------------------------------------------------- callbacks handed to the agent
    def _confirm(self, kind: str, cmd: str, where: str) -> str:
        return self.ui.permission(kind, cmd, where, self.inp)

    def _ask_user(self, q: str, options: list[str]) -> str:
        return self.ui.question(q, options, self.inp)

    def _keep_going(self, steps: int) -> int:
        return self.ui.keep_going(steps, self.cfg.extend_steps, self.inp)

    # ---------------------------------------------------------------- session / workspace
    def ensure_ws(self):
        if self.ws is None:
            self.p(self.c("90", "indexing repository and creating sandbox…"))
            with self.tel.timed("index"):
                self.ws = Workspace(self.cfg, self.llm, telemetry=self.tel)
        if self.agent is None or self.agent.ws is not self.ws or self.agent.session is not self.session:
            self.agent = AgentLoop(self.ws, self.llm, self.reg, self.mem, self.cfg, on_event=self.ui.on_event, session=self.session,
                                   perms=self.perms, ask_user=self._ask_user, confirm_continue=self._keep_going)

    def banner(self):
        st = self.ws.index.stats if self.ws else {}
        files, symbols = index_counts(st)
        self.ui.banner(__version__, self.llm.model, self.cfg.num_ctx, self.cfg.pack_budget, Path(self.cfg.repo).name,
                       files if self.ws else "?", symbols if self.ws else "?", len(self.reg.tools),
                       self.perms.mode, self.session.id, self.mem.tiers())
        if self.session.turns:
            self.p(self.c("90", f"  resumed session: {len(self.session.turns)} earlier turn(s), {len(self.session.steps)} steps — the agent remembers them"))

    def _readline(self):
        try:
            import atexit
            import readline
            hf = self.cfg.state_dir / "history"
            if hf.exists():
                read_history = getattr(readline, "read_history_file", None)
                if callable(read_history):
                    read_history(str(hf))
            write_history = getattr(readline, "write_history_file", None)
            if callable(write_history):
                atexit.register(lambda: write_history(str(hf)))
            cmds = sorted("/" + n[4:].replace("_", "-") for n in dir(self) if n.startswith("cmd_"))

            def complete(text, state):
                get_line_buffer = getattr(readline, "get_line_buffer", None)
                buf = get_line_buffer() if callable(get_line_buffer) else ""
                if text.startswith("/") and " " not in cast(str, buf).strip():
                    opts = [c for c in cmds if c.startswith(text)]
                elif text.startswith("@"):
                    pre = text[1:]
                    base = Path(self.cfg.repo)
                    d = (base / pre).parent if "/" in pre else base
                    opts = []
                    if d.is_dir():
                        for e in sorted(d.iterdir()):
                            rel = e.relative_to(base).as_posix() + ("/" if e.is_dir() else "")
                            if rel.startswith(pre) and not e.name.startswith("."):
                                opts.append("@" + rel)
                else:
                    opts = []
                return opts[state] if state < len(opts) else None
            set_completer_delims = getattr(readline, "set_completer_delims", None)
            set_completer = getattr(readline, "set_completer", None)
            parse_and_bind = getattr(readline, "parse_and_bind", None)
            if callable(set_completer_delims):
                set_completer_delims(" \t\n")
            if callable(set_completer):
                set_completer(complete)
            if callable(parse_and_bind):
                parse_and_bind("tab: complete")
        except Exception:
            pass

    def _prompt(self) -> str:
        sym, col = {"ask": ("❯", "36;1"), "auto": ("⚡", "33;1"), "plan": ("◇", "34;1")}.get(self.perms.mode, ("❯", "36;1"))
        return self.ui.rl(self.c(col, f"nsoh·{self.perms.mode} {sym} ")) if self.color else f"nsoh {self.perms.mode}> "

    def _read(self) -> str:
        line = self.inp(self._prompt()).rstrip()
        while line.endswith("\\"):
            line = line[:-1].rstrip() + "\n" + self.inp(self.ui.rl(self.c("90", "  … "))).rstrip()
        return line.strip()

    def _adopt_loaded_context(self, result: dict):
        context = result.get("num_ctx")
        if (result.get("ready") and result.get("model") in (None, self.llm.model)
                and isinstance(context, int) and not isinstance(context, bool) and context > 0):
            self.cfg.num_ctx = self.llm.num_ctx = context

    def start(self, warm: bool = True):
        self.ensure_ws()
        if warm and hasattr(self.llm, "url"):
            r = self.models.ensure(self.llm.model, self.cfg.num_ctx)
            self._adopt_loaded_context(r)
            if r.get("ready"):
                self.p(self.c("90", f"model loaded in {r['load_s']:.1f}s · {r.get('params', '?')} {r.get('quant', '')} · "
                                    f"ctx {self.cfg.num_ctx} · max ctx {r.get('max_ctx', '?')}"))
            else:
                self.p(self.c("31", "model not ready: ") + r.get("error", "unknown"))
            for w in r.get("warnings", []):
                self.p(self.c("33", "warning: ") + w)
        self.banner()
        if self.ui.live:
            self._readline()
        while self.running:
            try:
                self.p()
                line = self._read()
            except KeyboardInterrupt:
                # Ctrl-C at the idle prompt clears the line; it never ends the session (and drops no edits).
                self.p()
                self.p(self.c("90", "(line cleared · /quit or Ctrl-D to exit)"))
                continue
            except EOFError:
                self.p()
                break
            if line:
                self.handle(line)
        self.shutdown()

    def shutdown(self):
        self.ui.close()
        self.mem.ledger.save()
        saved = None
        if self.ws:
            try:                                    # the sandbox is about to be deleted: keep its verified edits
                saved = self.store().save_pending_agent(f"unapplied agent edits saved when session {self.session.id} ended")
            except Exception as exc:
                self.p(self.c("31", f"could not save the agent's sandbox edits: {type(exc).__name__}: {exc}"))
            if saved:
                self.session.mark_edits(f"saved:{saved}")
        if self.session.turns:
            self.session.save()
        else:
            self.session.discard_if_empty()                  # nothing was asked: leave no empty session behind
        pend = [e for e in self.store().pending() if not (saved and e.kind == "agent")] if self.ws else []
        if pend:
            self.p(self.c("33", f"{len(pend)} verified patch(es) were NOT applied to your repo:"))
            for e in pend:
                self.p("   " + e.line())
            self.p(self.c("33", "they are kept in .nsoh/runs/ (apply later with `nsoh apply-run <id>` or /apply <id>)."))
        if saved:
            self.p(self.c("33", f"the agent's unapplied sandbox edits were saved as {saved}: "
                                f"{Path(self.cfg.state_dir) / 'runs' / saved / 'patch.diff'}"))
        if self.session.turns:
            self.p(self.c("90", f"bye. session {self.session.id} saved — `nsoh -c` continues it (the agent keeps what it learned)."))
        else:
            self.p(self.c("90", "bye. (nothing was asked, so no session was saved)"))
        if self.ws:
            self.ws.close()
        self.mem.close()

    def handle(self, line: str):
        try:
            if line.startswith("!"):
                self.shell_passthrough(line[1:].strip())
            elif line.startswith("/"):
                self.slash(line)
            else:
                self.ask(line)
        except KeyboardInterrupt:
            self.ui.stop_spin()
            self.p(self.c("33", "interrupted"))
        except Exception as e:
            self.ui.stop_spin()
            self.p(self.c("31", f"error: {type(e).__name__}: {e}"))

    # ---------------------------------------------------------------- @file mentions
    MAX_ATTACHMENTS = 3

    def expand_mentions(self, text: str) -> tuple[str, str]:
        blocks, seen = [], set()

        def sub(m):
            rel, lo, hi = m.group(1), m.group(2), m.group(3)
            p = (self.ws.sb.path / rel) if self.ws else None
            if p is None or not p.is_file() or rel in seen:
                return m.group(0)
            seen.add(rel)
            lines = read_text(p).split("\n")
            a, b = (int(lo), int(hi or lo)) if lo else (1, min(len(lines), 120))
            a, b = max(1, a), max(1, b)
            if len(blocks) >= self.MAX_ATTACHMENTS:      # only the first few are sent: say so instead of claiming it was attached
                self.p(self.c("33", f"  ⊘ not attached {rel}:{a}-{b} (at most {self.MAX_ATTACHMENTS} attachments per message)"))
                return rel
            blocks.append(f"attached file: {rel} lines {a}-{b}\n" + "\n".join(lines[a - 1:b]))
            self.p(self.c("90", f"  ⊕ attached {rel}:{a}-{b}"))
            return rel
        out = re.sub(r"(?<![\w@])@([\w./\-]+?)(?::(\d+)(?:-(\d+))?)?(?=[\s,;:!?)]|$)", sub, text)
        return out, ("\n\n".join(blocks[:self.MAX_ATTACHMENTS]))

    # ---------------------------------------------------------------- agent turn
    def ask(self, text: str):
        self.ensure_ws()
        assert self.ws is not None
        assert self.agent is not None
        text, attach = self.expand_mentions(text)
        t0, g0, c0 = time.time(), self.tel.summary()["gen_tokens"], len(self.ws.commits)
        try:
            res = self.agent.run(text, editor="\n\n".join(x for x in (self.editor, attach) if x))
        finally:
            self.ui.stop_spin()
        self.ui.answer(res.final, res.ok, res.stopped, len(res.steps), time.time() - t0, self.tel.summary()["gen_tokens"] - g0)
        if len(self.ws.commits) > c0:
            self.p(self.c("32", f"\n  ✦ {len(self.ws.commits) - c0} verified edit(s) committed in the sandbox ({len(self.ws.commits)} total).") + self.c("90", "  /diff to review · /apply to write to your repo · /undo to discard"))
        self.footer()

    # ---------------------------------------------------------------- shell passthrough (!cmd)
    def shell_passthrough(self, command: str):
        if not command:
            return self.p("usage: !<shell command>   e.g. !git status")
        self.p(self.c("90", f"  $ {command}") + self.c("90", f"   (in {self.cfg.repo})"))
        t0 = time.time()
        if self.ui.live:                                  # real terminal: inherit stdio so interactive programs work
            rc = subprocess.call(command, shell=True, cwd=str(self.cfg.repo), env=child_env())
        else:
            res = run_shell(command, self.cfg.repo, min(self.cfg.shell_timeout * 5, 1800), on_line=lambda l: self.p("  " + self.c("90", "│ ") + sanitize(l)))
            rc = res.rc
        mark = self.c("32", "✓") if rc == 0 else self.c("31", "✗")
        self.p(f"  {self.c('90', '⎿')} {mark} exit {rc} · {time.time() - t0:.1f}s")
        if not is_readonly(command, "repo") and self.ws is not None:
            self.ws.repo_dirty = True
            self.p(self.c("90", "  (this may have changed your real tree; /sync refreshes the agent's sandbox)"))

    # ---------------------------------------------------------------- slash commands
    def _tool(self, name: str, **args):
        r = self.reg.call(name, args, ToolContext(self.ws, self.mem, self.cfg, self.llm, perms=self.perms, session=self.session))
        self.p((r.display or r.output) if r.ok else self.c("31", r.output))

    def slash(self, line: str):
        raw = line[1:].strip()
        split = raw.split(maxsplit=1) if raw else ["help"]
        cmd = split[0].lower().replace("-", "_")
        rest = split[1] if len(split) > 1 else ""
        fn = getattr(self, f"cmd_{cmd}", None)
        if fn is None:
            return self.p(self.c("33", f"unknown command /{split[0]}; /help lists them"))
        fn(self._args(rest), rest)

    @staticmethod
    def _args(rest: str) -> list[str]:
        """Separate arguments for the few commands that take several; unbalanced quotes fall back to whitespace."""
        try:
            return shlex.split(rest)
        except ValueError:
            return rest.split()

    def cmd_help(self, a, r): self.p(HELP)
    def cmd_quit(self, a, r): self.running = False
    cmd_exit = cmd_q = cmd_quit

    def cmd_tips(self, a, r):
        for t in TIPS:
            self.p("  • " + t)

    def cmd_cwd(self, a, r):
        self.p(f"repo     {self.cfg.repo}\nsandbox  {self.ws.sb.path if self.ws else '(not created yet)'}\nstate    {self.cfg.state_dir}\nsession  {self.session.path}")

    def cmd_status(self, a, r):
        self.ensure_ws()
        assert self.ws is not None
        self.footer()
        info = self.models.show(self.llm.model) if hasattr(self.llm, "url") else {}
        if info and "error" not in info:
            self.p(f"model {self.llm.model}: {info.get('params')} {info.get('quant')} · family {info.get('family')} · max ctx {info.get('max_ctx')} · {info.get('capabilities')}")
        files, symbols = index_counts(self.ws.index.stats)
        self.p(f"index: {files} files / {symbols} symbols · sandbox commits {len(self.ws.commits)} · memory {self.mem.tiers()}")

    def cmd_metrics(self, a, r): self.p(self.tel.render())
    cmd_usage = cmd_metrics

    def cmd_ctx(self, a, r):
        s = self.tel.summary()
        last = s["last"]
        usage = self.session.usage
        total = usage["prompt_tokens"] + usage["gen_tokens"]
        if usage["calls"]:
            noun = "call" if usage["calls"] == 1 else "calls"
            self.p(f"session total  {fmt_k(total)} tokens  (prompt {fmt_k(usage['prompt_tokens'])} + generated {fmt_k(usage['gen_tokens'])}; {usage['calls']} model {noun})")
        else:
            self.p("no model-token usage recorded for this session yet (no model calls yet)")
        if last:
            window, source = context_window(last, self._state())
            pct = last.ctx_pct_for(window)
            self.p(f"last request ({last.model or 'unknown model'})  {self.bar(pct)} {pct:.1f}%  {fmt_k(last.ctx_used)} / {fmt_k(window)} tokens")
            self.p(f"  prompt {fmt_k(last.prompt_tokens)} + generated {fmt_k(last.gen_tokens)} · {source}")
        if self.session.turns and not usage["calls"]:
            self.p(self.c("90", "Earlier calls in this saved session may predate token tracking and cannot be reconstructed."))
        self.p(self.c("90", "Cumulative totals follow this session across `/resume`; last-request context is separate because each call has its own window."))
    cmd_context = cmd_ctx

    def cmd_playbook(self, a, r):
        self.ensure_ws()
        assert self.ws is not None
        self.p(self.ws.toolbook.block(4000) or "nothing learned yet: the playbook fills up as tools are used (or run `nsoh learn`)")
        if self.agent is not None and self.agent.skills is not None:
            self.p(self.agent.skills.block(r or "", self.agent.policy.name, 3000) or "")

    def cmd_evidence(self, a, r):
        self.ensure_ws()
        assert self.ws is not None
        if not a:
            return self.p(f"{self.ws.evidence.count()} evidence item(s) stored (immutable). usage: /evidence <E-id> [page]")
        got = self.ws.evidence.page(a[0], int(a[1]) if len(a) > 1 and a[1].isdigit() else 1)
        if got is None:
            return self.p(self.c("31", f"no evidence {a[0]}"))
        self.p(f"{got[0]}\n" + self.c("90", f"[page of {got[1]}; source status={self.ws.evidence.status(a[0], self.ws.index)}]"))

    def cmd_symbols(self, a, r):
        self.ensure_ws()
        assert self.ws is not None
        ids, total = self.ws.book.list(a[0] if a else "", " ".join(a[1:]), 60)
        self.p(f"{len(ids)} of {total} valid symbol ids ({len(self.ws.book)} in the repo; persisted in .nsoh/symbolbook.json)\n" + "\n".join(ids))

    def cmd_learn(self, a, r):
        self.ensure_ws()
        assert self.ws is not None
        from .learn import learn
        res = learn(self.cfg, self.mem)
        self.ws.toolbook = type(self.ws.toolbook)(self.cfg.state_dir / "toolbook.json")
        self.agent = None
        self.p(f"learned: {res['sessions']} session(s), {res['calls']} calls, {res['skills']} recipe(s), {res['notes']} lesson note(s)")

    def cmd_tools(self, a, r): self.p(self.reg.specs())
    def cmd_find(self, a, r): self._tool("search_code", query=r, k=8)
    def cmd_map(self, a, r): self._tool("repo_map", **({"focus": r} if r else {}))
    def cmd_reach(self, a, r): self._tool("reach", symbol=r)
    def cmd_impact(self, a, r): self._tool("impact", symbol=r)

    def cmd_graph(self, a, r):
        g = self.session.got
        self.p(g.render() if g else "no reasoning graph yet — ask the agent something first")

    def cmd_facts(self, a, r):
        self.p(self.mem.ledger.render("", 30, 6000, kind="fact") or "no verified facts yet")
        rel = self.mem.ledger.render("", 30, 6000, kind="relation")
        if rel:
            self.p(self.c("1", "\nlearned relationships") + "\n" + rel)

    def cmd_memory(self, a, r): self.p(json.dumps(self.mem.tiers(), indent=2))

    def cmd_forget(self, a, r):
        self.mem.ledger.clear()
        self.p("verified facts and learned relationships wiped (notes and sessions are kept)")

    def cmd_remember(self, a, r):
        self.p(f"saved note #{self.mem.semantic.add(r)}") if r else self.p("usage: /remember <note>")

    def cmd_notes(self, a, r):
        for i, t in self.mem.semantic.all():
            self.p(f"#{i} {t}")

    # ---- permissions / modes
    def cmd_mode(self, a, r):
        if r not in ("ask", "auto", "plan"):
            return self.p(f"mode is {self.perms.mode}. usage: /mode ask|auto|plan")
        self.perms.mode = r
        self.p({"ask": "ask: read-only commands run freely; anything else asks you first",
                "auto": "auto: the agent runs commands without asking (deny rules and the hard-deny list still apply)",
                "plan": "plan: the agent is strictly read-only and ends with a plan"}[r])

    def _time_web_tools(self):
        from dataclasses import replace

        for name in ("web_search", "web_fetch", "web_follow"):
            tool = self.reg.tools.get(name)
            if tool is None:
                continue
            fn = tool.fn

            def timed(args, ctx, _fn=fn):
                with self.tel.timed("web"):
                   result = _fn(args, ctx)
                session = getattr(ctx, "session", None)
                if name in ("web_fetch", "web_follow") and result.ok and session is not None:
                   output = result.display or result.output
                   counter = (
                       "web_cache_hits"
                       if "cache: hit" in output
                       else "web_cache_misses"
                       if "cache: miss" in output
                       else None
                   )
                   if counter:
                       current = int(getattr(session, counter, 0) or 0)
                       setattr(session, counter, current + 1)
                return result

            self.reg.tools[name] = replace(tool, fn=timed)

    def cmd_web(self, a, r):
        from ..web.policy import set_web_access_enabled, web_access_enabled

        action = (r or "status").strip().casefold()
        if action == "on":
            set_web_access_enabled(self.cfg, True)
            return self.p("web access is on")
        if action == "off":
            set_web_access_enabled(self.cfg, False)
            return self.p("web access is off")
        if action != "status":
            return self.p("usage: /web [on|off|status]")

        providers = [
            f"SearXNG: {'configured' if getattr(self.cfg, 'web_searx_url', '') else 'not configured'} (health unqueried)",
            f"Brave: {'configured' if os.environ.get('NSOH_BRAVE_API_KEY') else 'not configured'} (health unqueried)",
            "DuckDuckGo: fallback (health unqueried)",
        ]
        cache = getattr(self.session, "web_fetches", {})
        cache = cache if isinstance(cache, dict) else {}
        hits = int(getattr(self.session, "web_cache_hits", 0) or 0)
        misses = int(getattr(self.session, "web_cache_misses", 0) or 0)
        total = hits + misses
        hit_rate = f"{hits}/{total} ({100 * hits / total:.0f}%)" if total else "0/0 (0%)"
        rules = [
            *getattr(self.perms, "allow", []),
            *getattr(self.perms, "session_allow", []),
            *getattr(self.perms, "deny", []),
        ]
        web_rules = [str(rule) for rule in rules if "web" in str(rule).casefold()]
        self.p(
            f"web access: {'on' if web_access_enabled(self.cfg) else 'off'}\n"
            f"provider health: {', '.join(providers)}\n"
            f"cache: {len(cache)} pages; hit rate {hit_rate}\n"
            f"rules: {', '.join(web_rules) if web_rules else 'none'}"
        )

    @staticmethod
    def _spec(r: str) -> str:
        return r if re.match(r"^(shell|write)(\(.*\))?$", r) else f"shell({r})"

    def cmd_allow(self, a, r):
        if not r:
            return self.p("usage: /allow shell(git push) | shell(pytest:*) | shell | write")
        self.perms.add(self._spec(r))
        self.p(f"allowed: {self._spec(r)} (saved)")

    def cmd_deny(self, a, r):
        if not r:
            return self.p("usage: /deny shell(rm) | shell(git push)")
        self.perms.add(self._spec(r), deny=True)
        self.p(f"denied: {self._spec(r)} (saved)")

    def cmd_permissions(self, a, r):
        self.p(f"mode  {self.perms.mode}\nallow {self.perms.allow + self.perms.session_allow or '—'}\ndeny  {self.perms.deny or '—'}")

    def cmd_steps(self, a, r):
        if r and not (r.isdigit() and int(r) > 0):
            return self.p(self.c("33", f"usage: /steps <n>   (a whole number of at least 1; now {self.cfg.max_steps})"))
        if r:
            self.cfg.max_steps = int(r)
        self.p(f"max_steps = {self.cfg.max_steps} model turns per message (+{self.cfg.extend_steps} each time you say keep going)")

    # ---- sessions
    def _resumable_sessions(self) -> list[dict]:
        return [s for s in Session.list(self.cfg.state_dir) if s["turns"]]

    def cmd_sessions(self, a, r):
        items = self._resumable_sessions()
        if not items:
            return self.p("no resumable sessions")
        for i, s in enumerate(items[:15], 1):
            cur = "*" if s["id"] == self.session.id else " "
            self.p(f"{cur}{i:>2}  {s['id']}  {s['turns']} turns · {s['steps']} steps   {s['title'][:60]}")

    def _swap_session(self, s: Session):
        if self.session is not s:
            self.session.discard_if_empty()
        self.session, self.agent = s, None
        self.tel.bind_session(s)
        self.ensure_ws()

    def cmd_resume(self, a, r):
        ref = r
        if not ref and self.ui.live:
            if not self._resumable_sessions():
                return self.p("no resumable sessions")
            self.cmd_sessions(a, "")
            try:
                ref = self.inp("Resume session by number or ID (Enter to cancel): ").strip()
            except EOFError:
                ref = ""
            if not ref:
                return self.p("session switch cancelled")
        if not ref:
            return self.cmd_sessions(a, r)
        s = Session.resolve(self.cfg.state_dir, ref)
        if s is None:
            return self.p(self.c("31", f"no session matches {ref!r}; use /sessions to list saved sessions"))
        if s.id == self.session.id:
            return             self.p(f"already in session {s.id}")
        self._swap_session(s)
        self.p(self.c("32", f"resumed {s.id}") + f" — {len(s.turns)} turns, {len(s.steps)} steps")
        for t in s.turns[-3:]:
            self.p(self.c("90", f"  [{t['n']}] {t['task'][:90]}") + "\n      " + (t.get("answer", "")[:200].replace("\n", " ")))
    cmd_switch = cmd_resume

    def cmd_new(self, a, r):
        self._swap_session(Session.new(self.cfg.state_dir))
        self.p(f"new session {self.session.id} (verified facts and learned relationships are kept; /forget wipes them)")

    def cmd_clear(self, a, r):
        if self.color:
            self.out.write("\x1b[2J\x1b[H")
        self.cmd_new(a, r)

    def cmd_compact(self, a, r):
        res = self.session.compact(store=self.ws.evidence if self.ws else None)
        before = len(self.mem.ledger.facts)
        self.mem.ledger.facts = [f for f in self.mem.ledger.facts if not f.stale]
        self.mem.ledger.save()
        self.p(f"compacted: {res['archived']} step output(s) archived losslessly in the evidence store (recall_step still returns them in full), "
               f"{res['freed_chars']} chars freed from the session file, dropped {before - len(self.mem.ledger.facts)} stale fact(s); turn digests kept")

    def cmd_share(self, a, r):
        path = Path(r) if r else self.cfg.state_dir / "sessions" / f"{self.session.id}.md"
        write_text(path, self.session.to_markdown())
        self.p(f"session written to {path}")

    def cmd_expand(self, a, r):
        rec = self.session.step(int(r)) if r.isdigit() else None
        if not rec:
            return self.p("usage: /expand <step number>")
        full = self.ws.evidence.get(rec["ev"]) if rec.get("ev") and self.ws is not None else None
        body = full["text"] if full else (rec["display"] or rec["obs"])
        self.p(sanitize(f"step {rec['n']}: {rec['tool']}({json.dumps(rec['args'], ensure_ascii=False)}) {'ok' if rec['ok'] else 'FAILED'}\n{body}"))

    # ---- /run + patches
    def cmd_run(self, a, r):
        if not r:
            return self.p("usage: /run <goal>")
        from ..orchestrator.machine import Orchestrator
        rep = Orchestrator(self.cfg, self.llm, log=lambda m: self.p(self.c("90", m))).run(r)
        self.p(rep.to_markdown())
        if rep.ok and rep.patch:
            self.p(self.c("32", f"\n  ✦ verified patch registered as {rep.run_id}") + self.c("90", f"  /diff {rep.run_id} to review · /apply {rep.run_id} to write it to your repo"))
        self.footer()

    def cmd_chat(self, a, r):
        self.p(self.c("90", "(streaming, no tools)"))
        res = self.llm.chat([{"role": "system", "content": "You are a concise coding assistant."}, {"role": "user", "content": r}],
                            temperature=self.cfg.temperature, purpose="chat", on_token=lambda t: self.ui.w(t))
        self.p()
        if not getattr(res, "ok", True):
            self.p(self.c("31", f"chat failed: {getattr(res, 'error', '') or 'unknown error'}"))
        self.footer()

    def _print_diff(self, patch: str):
        for l in (patch or "no changes").split("\n"):
            self.p(self.c("32", l) if l.startswith("+") and not l.startswith("+++") else self.c("31", l) if l.startswith("-") and not l.startswith("---")
                   else self.c("36", l) if l.startswith("@@") else l)

    def _pick(self, ref: str, verb: str):
        """Resolve which patch a command means. No ref + exactly one pending -> that one; several -> list them."""
        st = self.store()
        if ref:
            e, why = st.find(ref)
            if e is None:
                self.p(self.c("31", f"{why}. /patches lists them"))
            return e
        pend = st.pending()
        if len(pend) == 1:
            return pend[0]
        if not pend:
            self.p("no pending verified patches (the agent has no sandbox edits and no /run patch is waiting)")
            return None
        self.p(self.c("33", f"{len(pend)} patches are pending — say which one: /{verb} <id>"))
        for e in pend:
            self.p("   " + e.line())
        return None

    def cmd_patches(self, a, r):
        es = self.store().entries()
        if not es:
            return self.p("no verified patches yet (agent sandbox edits and /run results appear here)")
        for i, e in enumerate(es, 1):
            self.p(f"{i:>2}  {e.line()}")

    def cmd_diff(self, a, r):
        e = self._pick(r, "diff")
        if e:
            self.p(self.c("1", f"# {e.id} — {e.goal[:80]}"))
            self._print_diff(e.patch)

    def cmd_apply(self, a, r):
        e = self._pick(r, "apply")
        if not e:
            return
        st = self.store()
        if e.applied:
            return self.p(self.c("33", f"{e.id} was already applied to your repo"))
        ok, msg = st.check(e)
        if not ok:
            return self.p(self.c("31", f"cannot apply {e.id} cleanly: {msg[:300]}") + "\n" + self.c("90", "your repo changed since this patch was made; review it with /diff and apply by hand"))
        ok, msg = st.apply(e)
        if not ok:
            return self.p(self.c("31", f"could not apply: {msg[:500]}"))
        self.p(self.c("32", f"✔ {msg}"))
        if e.kind == "agent":
            self.session.mark_edits("applied")
            self.session.save()
        # The destination has changed. Rebuild the sandbox from that exact
        # destination so subsequent reads/edits cannot continue from a stale
        # pre-apply snapshot. This works for Git and non-Git destination folders.
        # A run patch keeps the agent's own pending edits (re-verified on the new tree, or saved under runs/).
        if self.ws is not None:
            try:
                info = st.after_apply(e)
                self.agent = None
                self.ensure_ws()
                self.p(self.c("90", f"  sandbox refreshed from {Path(self.cfg.repo).expanduser().resolve()}"))
                if info["dropped"]:
                    self.p(self.c("90", f"  {info['dropped']} sandbox commit(s) are now represented in the destination"))
                if info["carried"]:
                    self.p(self.c("90", f"  the agent's {info['carried']} pending edit(s) were re-verified and are still pending"))
                if info["saved"]:
                    self.session.mark_edits(f"saved:{info['saved']}")
                    self.session.save()
                    self.p(self.c("33", f"  the agent's pending edits could not be carried over ({info['error']}); "
                                        f"saved as {info['saved']}: {Path(self.cfg.state_dir) / 'runs' / info['saved'] / 'patch.diff'}"))
            except Exception as exc:
                self.p(self.c("33", f"  destination was updated, but sandbox refresh failed: {type(exc).__name__}: {exc}"))

    def cmd_undo(self, a, r):
        self.ensure_ws()
        assert self.ws is not None
        self.ws.undo_all()
        self.session.mark_edits("lost")
        self.p("sandbox reset to the original repo state (verified /run patches are untouched)")

    def _run_entry(self, ref: str):
        runs = self.store().runs()
        if not ref:
            return runs[0] if runs else None
        e, why = resolve_ref(runs, ref)
        if e is None:
            self.p(self.c("31", why))
        return e

    def cmd_run_history(self, a, r):
        runs = self.store().runs()
        if not runs:
            return self.p("no verified /run patches yet")
        for i, e in enumerate(runs, 1):
            self.p(f"{i:>2}  {e.line()}")
    cmd_runs = cmd_run_history

    def cmd_run_diff(self, a, r):
        e = self._run_entry(r)
        if not e:
            return self.p("no such run. /run-history lists them")
        self.p(self.c("1", f"# {e.id} — {e.goal[:80]}"))
        self._print_diff(e.patch)

    def cmd_run_apply(self, a, r):
        e = self._run_entry(r)
        if not e:
            return self.p("no such run. /run-history lists them")
        self.cmd_apply([e.id], e.id)

    def cmd_sync(self, a, r):
        self.ensure_ws()
        assert self.ws is not None
        dropped = self.ws.resync()
        if dropped:
            self.session.mark_edits("lost")
        self.agent = None
        self.ensure_ws()
        self.p("sandbox rebuilt from your current repo" + (f" ({dropped} unapplied sandbox edit(s) dropped)" if dropped else ""))

    # ---- editor context / models / settings
    def cmd_focus(self, a, r):
        self.ensure_ws()
        assert self.ws is not None
        if not r:
            self.editor = ""
            return self.p("editor context cleared")
        path, _, rng = r.partition(":")
        lo, _, hi = rng.partition("-")
        p = self.ws.sb.path / path
        if not p.is_file():
            return self.p(f"{path} not found")
        lines = read_text(p).split("\n")
        a0, b0 = (int(lo), int(hi if hi.isdigit() else lo)) if lo.isdigit() else (1, min(len(lines), 40))
        a0, b0 = max(1, a0), max(1, b0)
        self.editor = f"active file: {path}\nselected lines {a0}-{b0}:\n" + "\n".join(lines[a0 - 1:b0])
        self.p(f"attached {path}:{a0}-{b0} to the next prompts")

    def cmd_models(self, a, r):
        models, err = self.models.list_models()
        if err:
            return self.p(self.c("31", err))
        if not models:
            return self.p(f"no models installed on {self.models.url}; /pull <name> to get one")
        cur = self.llm.model if ":" in self.llm.model else f"{self.llm.model}:latest"
        for m in models:
            self.p(f"{'*' if m.get('name') in (self.llm.model, cur) else ' '} {m.get('name')}  {m.get('size', 0) / 1e9:.1f}GB")

    def cmd_model(self, a, r):
        if not r:
            return self.p(self.llm.model)
        if hasattr(self.llm, "url") and not self.models.has(r):
            return self.p(self.c("31", f"{r} is not installed; /pull {r}"))
        self.llm.model = self.cfg.model = r
        self.p(f"model set to {r}; /load to warm it")

    def cmd_load(self, a, r):
        res = self.models.ensure(r or self.llm.model, self.cfg.num_ctx)
        self._adopt_loaded_context(res)
        self.p(f"ready in {res['load_s']:.1f}s · ctx {self.cfg.num_ctx}" if res.get("ready") else self.c("31", res.get("error", "failed")))
        for w in res.get("warnings", []):
            self.p(self.c("33", "warning: ") + w)

    def cmd_unload(self, a, r):
        self.p("unloaded" if self.models.unload(r or self.llm.model) else self.c("31", f"unload failed: {self.models.last_error or 'unknown error'}"))

    def cmd_pull(self, a, r):
        last = {"s": ""}

        def prog(ev):
            s = ev.get("status", "")
            if ev.get("total"):
                s += f" {100 * ev.get('completed', 0) / ev['total']:.0f}%"
            if s != last["s"]:
                self.ui.w("\r" + s.ljust(60))
                last["s"] = s
        if not r:
            return self.p("usage: /pull <model>")
        ok = self.models.pull(r, prog)
        self.p("\n" + ("pulled" if ok else self.c("31", "pull failed: " + (getattr(self.models, "last_error", "") or "unknown error"))))

    TRUE_WORDS, FALSE_WORDS = ("true", "on", "yes", "1", "y"), ("false", "off", "no", "0", "n")
    MIN_VALUES = {"num_ctx": 1024, "pack_budget": 256, "map_budget": 0, "gen_reserve": 0, "max_steps": 1, "extend_steps": 0,
                  "n_samples": 1, "max_repairs": 0, "max_subtasks": 1, "max_also": 0, "loop_limit": 1, "invalid_limit": 1,
                  "shell_timeout": 1, "test_timeout": 1, "contract_timeout": 1, "max_changed_lines": 1}

    def cmd_tune(self, a, r):
        if not a:
            return self.p(f"temperature = {self.cfg.temperature:g}; ctx = {self.cfg.num_ctx}")
        if len(a) % 2:
            return self.p("usage: /tune [temperature <0..2>] [ctx <tokens>]")
        changes = {}
        for key, raw in zip(a[::2], a[1::2]):
            key = key.lower()
            if key in ("temperature", "temp"):
                if "temperature" in changes:
                    return self.p("temperature was specified more than once")
                try:
                    value = float(raw)
                except ValueError:
                    return self.p("temperature must be a number from 0 to 2")
                if not math.isfinite(value) or not 0 <= value <= 2:
                    return self.p("temperature must be a number from 0 to 2")
                changes["temperature"] = value
            elif key in ("ctx", "num_ctx"):
                if "num_ctx" in changes:
                    return self.p("ctx was specified more than once")
                try:
                    value = int(raw)
                except ValueError:
                    return self.p("ctx must be an integer of at least 1024")
                if value < 1024:
                    return self.p("ctx must be an integer of at least 1024")
                changes["num_ctx"] = value
            else:
                return self.p(f"unknown tuning option {key!r}; use temperature or ctx")
        if "temperature" in changes:
            self.cfg.temperature = changes["temperature"]
        if "num_ctx" in changes:
            self.cfg.num_ctx = self.llm.num_ctx = changes["num_ctx"]
        self.agent = None
        self.p(f"temperature = {self.cfg.temperature:g}; ctx = {self.cfg.num_ctx}")

    def cmd_set(self, a, r):
        if len(a) != 2 or not hasattr(self.cfg, a[0]) or a[0] in ("repo", "state_dir", "state_dirname"):
            return self.p("usage: /set <config key> <value>")
        key, text = a
        cur = getattr(self.cfg, key)
        if isinstance(cur, bool):
            if text.lower() not in self.TRUE_WORDS + self.FALSE_WORDS:
                return self.p(self.c("31", f"{key} takes true/false (on/off, yes/no, 1/0), not {text!r}"))
            val = text.lower() in self.TRUE_WORDS
        elif isinstance(cur, (int, float)):
            try:
                val = type(cur)(text)
            except ValueError:
                return self.p(self.c("31", f"{key} takes a {type(cur).__name__}, not {text!r}"))
            if key == "temperature" and (not math.isfinite(val) or not 0 <= val <= 2):
                return self.p(self.c("31", "temperature must be a number from 0 to 2"))
            low = self.MIN_VALUES.get(key, 0)
            if val < low:
                return self.p(self.c("31", f"{key} must be at least {low}"))
            if key in ("pack_budget", "map_budget", "gen_reserve") and val >= self.cfg.num_ctx:
                return self.p(self.c("31", f"{key} must be smaller than num_ctx ({self.cfg.num_ctx})"))
        elif isinstance(cur, str):
            val = text
        else:
            return self.p(self.c("31", f"{key} cannot be changed with /set ({type(cur).__name__} value); edit .nsoh/config.json"))
        setattr(self.cfg, key, val)
        if key == "num_ctx":
            self.llm.num_ctx = val
        elif key == "model":
            self.llm.model = val
        elif key == "embed_model" and hasattr(self.llm, "embed_model"):
            self.llm.embed_model = val
        elif key == "ollama_url":
            if hasattr(self.llm, "url"):
                self.llm.url = cast(str, val).rstrip("/")
            self.models = ModelManager(str(val))
        self.agent = None                                   # settings captured by the agent are rebuilt on the next message
        self.p(f"{key} = {val}")
