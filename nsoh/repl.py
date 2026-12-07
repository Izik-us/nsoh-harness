"""Interactive terminal environment: continuing agent session, live UI, shell access, slash commands."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .agent import AgentLoop
from .config import permission_store_path, remote_model_approved, remember_remote_model
from .memory.manager import MemoryManager
from .models import ModelManager
from .patches import PatchStore, resolve_run_reference
from .permissions import Permissions, is_readonly
from .session import Session
from .shell import run_shell
from .telemetry import Telemetry, context_window, fmt_k, model_state
from .textio import SafeOut, child_env, read_text, write_text
from .tools.builtin import default_registry
from .tools.registry import ToolContext
from .ui import TIPS, Ui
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
  /model <n>  /models  /load  /unload  /pull <n>  /set <key> <val>  /tips  /clear  /help  /quit"""


class Repl:
    def __init__(self, cfg, llm, tel: Telemetry, out=None, inp=None, color=None, workspace=None, session=None, perms=None, live=None):
        self.cfg, self.llm, self.tel = cfg, llm, tel
        self.out, self.inp = SafeOut(out or sys.stdout), inp or input
        self.color = (hasattr(self.out, "isatty") and self.out.isatty()) if color is None else color
        self.ui = Ui(self.out, self.color, live)
        self.models = ModelManager(cfg.ollama_url)
        self.ws, self.mem, self.reg = workspace, MemoryManager(cfg), default_registry()
        self.session = session or Session.new(cfg.state_dir)
        self.tel.bind_session(self.session)
        self.perms = perms or Permissions(permission_store_path(cfg.repo))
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
        return model_state(self.cfg.ollama_url, self.llm.model) if hasattr(self.llm, "url") else None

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
        self.ui.banner(__version__, self.llm.model, self.cfg.num_ctx, self.cfg.pack_budget, Path(self.cfg.repo).name,
                       st.get("files", "?"), st.get("symbols", "?"), len(self.reg.tools), self.perms.mode, self.session.id, self.mem.tiers())
        if self.session.turns:
            self.p(self.c("90", f"  resumed session: {len(self.session.turns)} earlier turn(s), {len(self.session.steps)} steps — the agent remembers them"))

    def _readline(self):
        try:
            import atexit
            import readline
            hf = self.cfg.state_dir / "history"
            if hf.exists():
                readline.read_history_file(str(hf))
            atexit.register(lambda: readline.write_history_file(str(hf)))
            cmds = sorted("/" + n[4:].replace("_", "-") for n in dir(self) if n.startswith("cmd_"))

            def complete(text, state):
                buf = readline.get_line_buffer()
                if text.startswith("/") and " " not in buf.strip():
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
            readline.set_completer_delims(" \t\n")
            readline.set_completer(complete)
            readline.parse_and_bind("tab: complete")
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

    def _confirm_remote_model(self) -> bool:
        if remote_model_approved(self.cfg.repo, self.cfg.ollama_url):
            return True
        self.p(self.c("33", "  ⚠ This repository configures a non-local model server."))
        self.p(self.c("33", f"  {self.cfg.ollama_url} may receive source code and prompts from this repository."))
        try:
            answer = self.inp("  Send repository context to this server? [y/N] ").strip().casefold()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer not in {"y", "yes"}:
            self.p(self.c("31", "  remote model server not approved; no repository context was sent"))
            self.running = False
            return False
        path = remember_remote_model(self.cfg.repo, self.cfg.ollama_url)
        self.p(self.c("90", f"  approval saved per repository in user config: {path}"))
        return True

    def start(self, warm: bool = True):
        if not self._confirm_remote_model():
            return
        self.ensure_ws()
        if warm and hasattr(self.llm, "url"):
            r = self.models.ensure(self.llm.model, self.cfg.num_ctx)
            if r.get("ready"):
                self.p(self.c("90", f"model loaded in {r['load_s']:.1f}s · {r.get('params', '?')} {r.get('quant', '')} · max ctx {r.get('max_ctx', '?')}"))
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
                # Ctrl-C at the idle prompt clears the current input line.
                # It is not a quit signal and must not discard the workspace.
                self.p()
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
        self.session.save()
        if self.ws is not None:
            agent_entry = self.store().agent()
            if agent_entry is not None and not agent_entry.applied:
                recovery_path = self.store().save_recovery(
                    agent_entry.patch, f"Recovered unapplied agent edits from session {self.session.id} on shutdown"
                )
                self.ws.undo_all()
                self.p(self.c("32", f"  unapplied agent edits saved to {recovery_path}"))
        pend = self.store().pending() if self.ws else []
        if pend:
            self.p(self.c("33", f"{len(pend)} verified patch(es) were NOT applied to your repo:"))
            for e in pend:
                self.p("   " + e.line())
            self.p(self.c("33", "/run patches are kept in .nsoh/runs/ (apply later with `nsoh apply-run <id>`); sandbox edits from the agent are discarded now."))
        self.p(self.c("90", f"bye. session {self.session.id} saved — `nsoh -c` continues it (the agent keeps what it learned)."))
        if self.ws:
            self.ws.close()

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
            blocks.append(f"attached file: {rel} lines {a}-{b}\n" + "\n".join(lines[a - 1:b]))
            self.p(self.c("90", f"  ⊕ attached {rel}:{a}-{b}"))
            return rel
        out = re.sub(r"(?<![\w@])@([\w./\-]+?)(?::(\d+)(?:-(\d+))?)?(?=[\s,;:!?)]|$)", sub, text)
        return out, ("\n\n".join(blocks[:3]))

    # ---------------------------------------------------------------- agent turn
    def ask(self, text: str):
        self.ensure_ws()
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
            res = run_shell(command, self.cfg.repo, self.cfg.shell_timeout * 5, on_line=lambda l: self.p("  " + self.c("90", "│ ") + l))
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
        parts = shlex.split(raw) if raw else ["help"]
        cmd, args = parts[0].lower().replace("-", "_"), parts[1:]
        split = raw.split(maxsplit=1)
        rest = split[1] if len(split) > 1 else ""
        fn = getattr(self, f"cmd_{cmd}", None)
        if fn is None:
            return self.p(self.c("33", f"unknown command /{parts[0]}; /help lists them"))
        fn(args, rest)

    def cmd_help(self, a, r): self.p(HELP)
    def cmd_quit(self, a, r): self.running = False
    cmd_exit = cmd_q = cmd_quit

    def cmd_tips(self, a, r):
        for t in TIPS:
            self.p("  • " + t)

    def cmd_cwd(self, a, r):
        self.p(f"repo     {self.cfg.repo}\nsandbox  {self.ws.sb.path if self.ws else '(not created yet)'}\nstate    {self.cfg.state_dir}\nsession  {self.session.path}")

    def cmd_status(self, a, r):
        self.footer()
        info = self.models.show(self.llm.model) if hasattr(self.llm, "url") else {}
        if info and "error" not in info:
            self.p(f"model {self.llm.model}: {info.get('params')} {info.get('quant')} · family {info.get('family')} · max ctx {info.get('max_ctx')} · {info.get('capabilities')}")
        self.p(f"index: {self.ws.index.stats['files']} files / {self.ws.index.stats['symbols']} symbols · sandbox commits {len(self.ws.commits)} · memory {self.mem.tiers()}")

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
        self.p(self.ws.toolbook.block(4000) or "nothing learned yet: the playbook fills up as tools are used (or run `nsoh learn`)")
        if self.agent is not None and self.agent.skills is not None:
            self.p(self.agent.skills.block(r or "", self.agent.policy.name, 3000) or "")

    def cmd_evidence(self, a, r):
        if not a:
            return self.p(f"{self.ws.evidence.count()} evidence item(s) stored (immutable). usage: /evidence <E-id> [page]")
        got = self.ws.evidence.page(a[0], int(a[1]) if len(a) > 1 and a[1].isdigit() else 1)
        if got is None:
            return self.p(self.c("31", f"no evidence {a[0]}"))
        self.p(f"{got[0]}\n" + self.c("90", f"[page of {got[1]}; source status={self.ws.evidence.status(a[0], self.ws.index)}]"))

    def cmd_symbols(self, a, r):
        ids, total = self.ws.book.list(a[0] if a else "", " ".join(a[1:]), 60)
        self.p(f"{len(ids)} of {total} valid symbol ids ({len(self.ws.book)} in the repo; persisted in .nsoh/symbolbook.json)\n" + "\n".join(ids))

    def cmd_learn(self, a, r):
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
        if r.isdigit() and int(r) > 0:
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
        self.p(f"step {rec['n']}: {rec['tool']}({json.dumps(rec['args'], ensure_ascii=False)}) {'ok' if rec['ok'] else 'FAILED'}\n{rec['display'] or rec['obs']}")

    # ---- /run + patches
    def cmd_run(self, a, r):
        if not r:
            return self.p("usage: /run <goal>")
        from .orchestrator.machine import Orchestrator
        rep = Orchestrator(self.cfg, self.llm, log=lambda m: self.p(self.c("90", m))).run(r)
        self.p(rep.to_markdown())
        if rep.ok and rep.patch:
            self.p(self.c("32", f"\n  ✦ verified patch registered as {rep.run_id}") + self.c("90", f"  /diff {rep.run_id} to review · /apply {rep.run_id} to write it to your repo"))
        self.footer()

    def cmd_chat(self, a, r):
        self.p(self.c("90", "(streaming, no tools)"))
        self.llm.chat([{"role": "system", "content": "You are a concise coding assistant."}, {"role": "user", "content": r}],
                      temperature=0.4, purpose="chat", on_token=lambda t: self.ui.w(t))
        self.p()
        self.footer()

    def _print_diff(self, patch: str):
        for l in (patch or "no changes").split("\n"):
            self.p(self.c("32", l) if l.startswith("+") and not l.startswith("+++") else self.c("31", l) if l.startswith("-") and not l.startswith("---")
                   else self.c("36", l) if l.startswith("@@") else l)

    def _pick(self, ref: str, verb: str):
        """Resolve which patch a command means. No ref + exactly one pending -> that one; several -> list them."""
        st = self.store()
        if ref:
            e = st.get(ref)
            if e is None:
                self.p(self.c("31", f"no patch '{ref}'. /patches lists them"))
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
        # A run patch targets the real repository, not the interactive agent's
        # pending patch. Preserve that patch before resync destroys the old sandbox.
        pending_agent_patch = ""
        if e.kind == "run" and self.ws is not None and self.ws.commits:
            pending_agent_patch = self.ws.patch()
        ok, msg = st.apply(e)
        if not ok:
            return self.p(self.c("31", f"could not apply: {msg[:500]}"))
        self.p(self.c("32", f"✔ {msg}"))
        if self.ws is not None:
            try:
                dropped = self.ws.resync()
                self.agent = None
                if pending_agent_patch:
                    title = f"restored agent edits after applying run {e.id}"
                    try:
                        restored = self.ws.try_patch(pending_agent_patch, title=title)
                    except Exception as exc:
                        restored = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    if restored.get("ok"):
                        self.ensure_ws()
                        self.p(self.c("90", f"  sandbox refreshed from {Path(self.cfg.repo).expanduser().resolve()}"))
                        self.p(self.c("32", f"  preserved {len(self.ws.commits)} pending agent edit commit(s) in the sandbox; they have NOT been applied to your repo"))
                    else:
                        recovery_goal = f"Recovered pending agent edits after applying run patch {e.id}"
                        recovery_path = st.save_recovery(pending_agent_patch, recovery_goal)
                        self.ensure_ws()
                        reason = restored.get("error") or "; ".join(
                            v.summary for v in restored.get("verdicts", []) if getattr(v, "failed", False)
                        ) or "the patch did not pass verification against the updated repository"
                        self.p(self.c("33", f"  agent edits could not be safely restored: {str(reason)[:300]}"))
                        self.p(self.c("33", f"  recovery patch saved to {recovery_path}; it remains unapplied and is available in /patches"))
                else:
                    self.ensure_ws()
                    self.p(self.c("90", f"  sandbox refreshed from {Path(self.cfg.repo).expanduser().resolve()}"))
                    if e.kind == "agent" and dropped:
                        self.p(self.c("90", f"  {dropped} agent commit(s) are represented in the destination"))
            except Exception as exc:
                if pending_agent_patch:
                    try:
                        recovery_path = st.save_recovery(
                            pending_agent_patch, f"Recovered pending agent edits after applying run patch {e.id}"
                        )
                        self.p(self.c("33", f"  sandbox refresh failed; pending agent edits saved to {recovery_path}"))
                    except Exception as save_exc:
                        self.p(self.c("31", f"  destination updated, but sandbox refresh and patch recovery failed: {type(save_exc).__name__}: {save_exc}"))
                self.p(self.c("33", f"  destination was updated, but sandbox refresh failed: {type(exc).__name__}: {exc}"))

    def cmd_undo(self, a, r):
        self.ws.undo_all()
        self.p("sandbox reset to the original repo state (verified /run patches are untouched)")

    def _run_entry(self, ref: str):
        entry, error = resolve_run_reference(self.store().runs(), ref)
        self._run_entry_error = error
        return entry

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
            return self.p(self._run_entry_error or "no such run. /run-history lists them")
        self.p(self.c("1", f"# {e.id} — {e.goal[:80]}"))
        self._print_diff(e.patch)

    def cmd_run_apply(self, a, r):
        e = self._run_entry(r)
        if not e:
            return self.p(self._run_entry_error or "no such run. /run-history lists them")
        self.cmd_apply([e.id], e.id)

    def cmd_sync(self, a, r):
        dropped = self.ws.resync()
        self.agent = None
        self.ensure_ws()
        self.p("sandbox rebuilt from your current repo" + (f" ({dropped} unapplied sandbox edit(s) dropped)" if dropped else ""))

    # ---- editor context / models / settings
    def cmd_focus(self, a, r):
        if not r:
            self.editor = ""
            return self.p("editor context cleared")
        path, _, rng = r.partition(":")
        lo, _, hi = rng.partition("-")
        p = self.ws.sb.path / path
        if not p.is_file():
            return self.p(f"{path} not found")
        lines = read_text(p).split("\n")
        a0, b0 = (int(lo), int(hi or lo)) if lo.isdigit() else (1, min(len(lines), 40))
        self.editor = f"active file: {path}\nselected lines {a0}-{b0}:\n" + "\n".join(lines[a0 - 1:b0])
        self.p(f"attached {path}:{a0}-{b0} to the next prompts")

    def cmd_models(self, a, r):
        for m in self.models.tags():
            self.p(f"{'*' if m['name'].split(':')[0] == self.llm.model.split(':')[0] else ' '} {m['name']}  {m.get('size', 0) / 1e9:.1f}GB")

    def cmd_model(self, a, r):
        if not r:
            return self.p(self.llm.model)
        if hasattr(self.llm, "url") and not self.models.has(r):
            return self.p(self.c("31", f"{r} is not installed; /pull {r}"))
        self.llm.model = self.cfg.model = r
        self.p(f"model set to {r}; /load to warm it")

    def cmd_load(self, a, r):
        res = self.models.ensure(r or self.llm.model, self.cfg.num_ctx)
        self.p(f"ready in {res['load_s']:.1f}s" if res.get("ready") else self.c("31", res.get("error", "failed")))
        for w in res.get("warnings", []):
            self.p(self.c("33", "warning: ") + w)

    def cmd_unload(self, a, r): self.p("unloaded" if self.models.unload(r or self.llm.model) else "failed")

    def cmd_pull(self, a, r):
        last = {"s": ""}

        def prog(ev):
            s = ev.get("status", "")
            if ev.get("total"):
                s += f" {100 * ev.get('completed', 0) / ev['total']:.0f}%"
            if s != last["s"]:
                self.ui.w("\r" + s.ljust(60))
                last["s"] = s
        ok = self.models.pull(r, prog)
        self.p("\n" + ("pulled" if ok else "failed"))

    def cmd_set(self, a, r):
        if len(a) != 2 or not hasattr(self.cfg, a[0]):
            return self.p("usage: /set <config key> <value>")
        cur = getattr(self.cfg, a[0])
        val = type(cur)(a[1]) if not isinstance(cur, (tuple, Path)) else cur
        setattr(self.cfg, a[0], val)
        if a[0] == "num_ctx":
            self.llm.num_ctx = val
        self.p(f"{a[0]} = {val}")
