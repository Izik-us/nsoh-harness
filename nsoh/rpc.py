"""JSON-lines RPC over stdio for the VS Code extension. Requests {id, method, params}; replies {id, result|error};
async events {event, data} (step / metrics / log).

``ask`` takes two optional params, so older clients see no change:
  stream: true       also send answer {text} events, and answer_reset when a new model turn starts
  cancel_file: path  stop the request once the client creates this file (the server reads stdin only between requests)"""

from __future__ import annotations

import json
import os
import sys

from .textio import setup_stdio

from .agent import AgentLoop
from .memory.manager import MemoryManager
from .models import ModelManager
from .patches import PatchStore
from .permissions import Permissions
from .session import Session
from .stream import AnswerStream
from .telemetry import Telemetry, model_state
from .tools.builtin import default_registry
from .tools.registry import ToolContext
from .workspace import Workspace


class RpcServer:
    def __init__(self, cfg, llm, tel: Telemetry, fin=None, fout=None):
        self.cfg, self.llm, self.tel = cfg, llm, tel
        if fin is None and fout is None:
            setup_stdio()  # JSON-lines over pipes are UTF-8, never the Windows ANSI page
        self.fin, self.fout = fin or sys.stdin, fout or sys.stdout
        self.ws, self.mem, self.reg = None, MemoryManager(cfg), default_registry()
        self.session = Session.new(cfg.state_dir)
        self.perms = Permissions(
            cfg.permissions_path
        )  # user-level rules; no interactive approver: only read-only commands run
        self.running = True
        tel.listener = self._metrics

    def emit(self, event: str, data: dict):
        self.fout.write(json.dumps({"event": event, "data": data}) + "\n")
        self.fout.flush()

    def _metrics(self, s):
        self.emit(
            "metrics",
            {
                "model": s.model or self.llm.model,
                "tps": s.gen_tps,
                "ctx_pct": s.ctx_pct,
                "ttft": s.ttft,
                "line": s.line(),
            },
        )

    def _ws(self) -> Workspace:
        if self.ws is None:
            self.ws = Workspace(self.cfg, self.llm, telemetry=self.tel)
        return self.ws

    @staticmethod
    def _editor(e: dict | None) -> str:
        if not e:
            return ""
        parts = [f"active file: {e.get('file', '?')} ({e.get('language', '')})"]
        if e.get("selection"):
            parts.append("selected text:\n" + str(e["selection"])[:1500])
        for d in (e.get("diagnostics") or [])[:8]:
            parts.append(f"diagnostic line {d.get('line')}: {d.get('message')}")
        if e.get("line"):
            parts.append(
                f"cursor on line {e['line']}: {str(e.get('line_text', ''))[:200]}"
            )
        return "\n".join(parts)

    def _on_agent_event(self, stream: bool, cancel_file: str):
        answer = AnswerStream()

        def on_event(kind, data):
            # KeyboardInterrupt is the agent loop's own stop path: it saves the session and returns "interrupted".
            if (
                cancel_file
                and kind in ("thinking", "token", "step")
                and os.path.exists(cancel_file)
            ):
                raise KeyboardInterrupt
            if kind == "step":
                st = data["step"]
                self.emit(
                    "step",
                    {
                        "n": st.n,
                        "tool": st.tool,
                        "ok": st.ok,
                        "summary": st.summary,
                        "output": st.text,
                        "thought": st.thought,
                    },
                )
            elif stream and kind == "thinking":
                answer.reset()
                self.emit("answer_reset", {})
            elif stream and kind == "token":
                text = answer.feed(data["text"])
                if text:
                    self.emit("answer", {"text": text})

        return on_event

    def dispatch(self, method: str, p: dict):
        if method == "status":
            ws = self._ws()
            return {
                "model": self.llm.model,
                "repo": str(self.cfg.repo),
                "files": ws.index.stats["files"],
                "symbols": ws.index.stats["symbols"],
                "model_state": model_state(self.cfg.ollama_url, self.llm.model)
                if hasattr(self.llm, "url")
                else None,
                "metrics": self.tel.render(),
                "memory": self.mem.tiers(),
                "commits": len(ws.commits),
            }
        if method == "load":
            return ModelManager(self.cfg.ollama_url).ensure(
                p.get("model") or self.llm.model, self.cfg.num_ctx
            )
        if method == "ask":
            ws = self._ws()
            ag = AgentLoop(
                ws,
                self.llm,
                self.reg,
                self.mem,
                self.cfg,
                session=self.session,
                perms=self.perms,
                on_event=self._on_agent_event(
                    bool(p.get("stream")), str(p.get("cancel_file") or "")
                ),
            )
            res = ag.run(str(p.get("task", "")), editor=self._editor(p.get("editor")))
            return {
                "answer": res.final,
                "ok": res.ok,
                "stopped": res.stopped,
                "steps": len(res.steps),
                "patch": res.patch,
                "session": self.session.id,
            }
        if method == "run":
            from .orchestrator.machine import Orchestrator

            rep = Orchestrator(
                self.cfg, self.llm, log=lambda m: self.emit("log", {"msg": m})
            ).run(str(p.get("goal", "")))
            return {
                "ok": rep.ok,
                "report": rep.to_markdown(),
                "patch": rep.patch,
                "patch_path": rep.patch_path,
            }
        if method == "patches":
            return {
                "patches": [
                    {
                        "id": e.id,
                        "kind": e.kind,
                        "goal": e.goal,
                        "applied": e.applied,
                        "files": e.files,
                    }
                    for e in PatchStore(self.cfg, self.ws).entries()
                ]
            }
        if method in ("patch_diff", "patch_apply"):
            st = PatchStore(self.cfg, self.ws)
            e = st.get(p.get("id"))
            if e is None:
                raise ValueError("no such patch")
            if method == "patch_diff":
                return {"patch": e.patch}
            return self._apply_entry(st, e)
        if method == "patch":
            return {"patch": self._ws().patch()}
        if method == "apply":
            st = PatchStore(self.cfg, self._ws())
            e = st.agent()
            if e is None:
                return {
                    "ok": False,
                    "message": "no pending sandbox edits to apply",
                    "applied": False,
                    "id": "agent",
                    "commits": len(self.ws.commits),
                }
            return self._apply_entry(st, e)
        if method == "undo":
            self._ws().undo_all()
            self.session.mark_edits("lost")
            return {"ok": True}
        if method in ("find", "reach", "impact"):
            tool = {"find": "search_code", "reach": "reach", "impact": "impact"}[method]
            args = (
                {"query": p.get("query", "")}
                if method == "find"
                else {"symbol": p.get("symbol", "")}
            )
            r = self.reg.call(
                tool, args, ToolContext(self._ws(), self.mem, self.cfg, self.llm)
            )
            return {"ok": r.ok, "output": r.output}
        if method == "tools":
            return {"tools": [t.spec() for t in self.reg.tools.values()]}
        if method == "shutdown":
            self.running = False
            return {"ok": True}
        raise ValueError(f"unknown method {method}")

    def _apply_entry(self, st: PatchStore, e) -> dict:
        """Same path as the REPL's /apply: check, apply, then rebuild the sandbox from the changed destination (the
        agent's pending edits survive a run patch). The result carries the applied state for the extension."""
        if e.applied:
            return {
                "ok": False,
                "message": f"{e.id} was already applied",
                "applied": True,
                "id": e.id,
                "commits": len(self.ws.commits) if self.ws else 0,
            }
        ok, msg = st.check(e)
        if ok:
            ok, msg = st.apply(e)
        res = {"ok": ok, "message": msg, "applied": ok, "id": e.id}
        if ok:
            if e.kind == "agent":
                self.session.mark_edits("applied")
            try:
                info = st.after_apply(e)
                res.update(refreshed=True, carried=info["carried"], saved=info["saved"])
                if info["saved"]:
                    self.session.mark_edits(f"saved:{info['saved']}")
                    res["message"] += (
                        f"; the agent's pending edits could not be carried over ({info['error']}) "
                        f"and were saved as {info['saved']}"
                    )
            except Exception as exc:
                res.update(refreshed=False)
                res["message"] += (
                    f"; destination updated but sandbox refresh failed: {type(exc).__name__}: {exc}"
                )
            self.session.save()
        res["commits"] = len(self.ws.commits) if self.ws else 0
        return res

    def serve(self):
        try:
            self._serve()
        finally:
            if self.ws:
                try:  # the sandbox is about to go: keep unapplied verified edits
                    saved = PatchStore(self.cfg, self.ws).save_pending_agent(
                        f"unapplied agent edits saved when RPC session {self.session.id} ended"
                    )
                    if saved:
                        self.session.mark_edits(f"saved:{saved}")
                        self.session.save()
                except Exception:
                    pass
                self.ws.close()

    def _serve(self):
        for line in self.fin:
            if not line.strip():
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(req, dict):
                self.fout.write(
                    json.dumps(
                        {
                            "id": None,
                            "error": {
                                "message": "invalid request: expected a JSON object"
                            },
                        }
                    )
                    + "\n"
                )
                self.fout.flush()
                continue
            try:
                res = {
                    "id": req.get("id"),
                    "result": self.dispatch(
                        req.get("method", ""), req.get("params") or {}
                    ),
                }
            except Exception as e:
                res = {
                    "id": req.get("id"),
                    "error": {"message": f"{type(e).__name__}: {e}"},
                }
            self.fout.write(json.dumps(res, default=str) + "\n")
            self.fout.flush()
            if not self.running:
                break
