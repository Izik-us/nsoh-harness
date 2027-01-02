"""JSON-lines RPC over stdio for the VS Code extension. Requests {id, method, params}; replies {id, result|error};
async events {event, data} (step / metrics / log)."""
from __future__ import annotations

import json
import sys

from .core.agent import AgentLoop
from .core.models import ModelManager
from .core.session import Session
from .core.workspace import Workspace
from .index.store import index_counts
from .llm import providers as llm_providers
from .memory.manager import MemoryManager
from .patches import PatchStore
from .tools.builtin import default_registry
from .tools.registry import ToolContext
from .utilities.permissions import Permissions, rule_for
from .utilities.telemetry import Telemetry, model_state
from .utilities.textio import setup_stdio


class RpcServer:
    def __init__(self, cfg, llm, tel: Telemetry, fin=None, fout=None):
        self.cfg, self.llm, self.tel = cfg, llm, tel
        if fin is None and fout is None:
            setup_stdio()                       # JSON-lines over pipes are UTF-8, never the Windows ANSI page
        self.fin, self.fout = fin or sys.stdin, fout or sys.stdout
        self.ws, self.mem, self.reg = None, MemoryManager(cfg), default_registry()
        self.session = Session.new(cfg.state_dir)
        self.perms = Permissions(cfg.permissions_path)   # user-level rules; no interactive approver: only read-only commands run
        self.running = True
        self._interactive_seq = 0
        tel.listener = self._metrics
        pid = str(getattr(llm, "provider", "ollama") or "ollama")
        spec = llm_providers.get_provider(pid) or llm_providers.get_provider("ollama")
        assert spec is not None
        self.provider = spec["id"]
        self.provider_name = spec["name"]
        self.api_key = str(getattr(llm, "api_key", "") or "")
        self.active_url = str(getattr(llm, "url", "") or cfg.ollama_url).rstrip("/")
        self.perms.ask = self._confirm

    def _swap_llm(self, llm):
        self.llm = llm
        if self.ws is not None:
            self.ws.llm = llm
            if getattr(self.ws, "search", None) is not None:
                self.ws.search.llm = llm

    def _provider_request(self, p: dict) -> tuple[dict, str, str, str]:
        pid = str(p.get("provider") or "").strip().lower()
        if not pid and p.get("url"):
            pid = llm_providers.infer_provider(str(p.get("url")))
        if not pid:
            pid = self.provider or "ollama"
        pid = llm_providers.normalize_provider_id(pid)
        spec = llm_providers.get_provider(pid)
        if spec is None:
            raise ValueError(f"unknown provider {pid!r}")
        same = pid == self.provider
        url = llm_providers.normalize_url(p.get("url") or (self.active_url if same else "") or spec["url"])
        api_key = str(p.get("api_key") or "").strip()
        if not api_key and same:
            api_key = self.api_key
        if not api_key:
            api_key = llm_providers.env_key(pid)
        return spec, pid, url, api_key

    def emit(self, event: str, data: dict):
        self.fout.write(json.dumps({"event": event, "data": data}) + "\n")
        self.fout.flush()

    def _metrics(self, s):
        self.emit("metrics", {"model": s.model or self.llm.model, "tps": s.gen_tps, "ctx_pct": s.ctx_pct, "ttft": s.ttft, "line": s.line()})

    def _wait_reply(self, method: str, request_id: int):
        while True:
            line = self.fin.readline()
            if not line:
                raise EOFError("RPC input closed while waiting for an interactive reply")
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(req, dict) or req.get("method") != method:
                continue
            params = req.get("params") or {}
            if params.get("request_id") == request_id:
                self.fout.write(json.dumps({"id": req.get("id"), "result": {"ok": True}}) + "\n")
                self.fout.flush()
                return params.get("value")

    def _interactive(self, event: str, data: dict):
        self._interactive_seq += 1
        request_id = self._interactive_seq
        data = dict(data)
        data["request_id"] = request_id
        self.emit(event, data)
        return self._wait_reply("interactive_reply", request_id)

    def _editor_call(self, method: str, params: dict) -> dict:
        self._interactive_seq += 1
        request_id = self._interactive_seq
        self.emit("editor_request", {"request_id": request_id, "method": method, "params": params})
        value = self._wait_reply("editor_reply", request_id)
        if not isinstance(value, dict) or not value.get("ok"):
            raise RuntimeError(str((value or {}).get("error") or "Neovim editor call failed"))
        return value.get("result") or {}

    def _confirm(self, kind: str, cmd: str, where: str) -> str:
        return str(self._interactive("permission", {
            "kind": kind, "cmd": cmd, "where": where, "rule": rule_for(kind, cmd),
        }) or "n")

    def _ask_user(self, q: str, options: list[str]) -> str:
        return str(self._interactive("ask_user", {"question": q, "options": options}) or "")

    def _keep_going(self, steps: int) -> int:
        value = self._interactive("keep_going", {"steps": steps})
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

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
        return "\n".join(parts)

    def dispatch(self, method: str, p: dict):
        if method == "status":
            from .utilities.mcp_detect import detect_mcp_servers

            ws = self._ws()
            mcp = detect_mcp_servers(self.cfg.repo)
            ollama_state = (model_state(self.cfg.ollama_url, self.llm.model)
                            if self.provider == "ollama" and hasattr(self.llm, "url") else None)
            files, symbols = index_counts(ws.index.stats)
            return {"model": self.llm.model, "repo": str(self.cfg.repo), "files": files, "symbols": symbols,
                    "provider": self.provider, "provider_name": self.provider_name, "url": self.active_url,
                    "ollama_url": self.cfg.ollama_url, "model_state": ollama_state,
                    "metrics": self.tel.render(), "memory": self.mem.tiers(), "commits": len(ws.commits),
                    "permissions": {"mode": self.perms.mode,
                                    "allow": len(self.perms.allow) + len(self.perms.session_allow),
                                    "deny": len(self.perms.deny)},
                    "mcp": {"count": len(mcp["servers"]),
                            "nsoh": any(s.get("nsoh") for s in mcp["servers"])}}
        if method == "providers":
            probe = bool(p.get("probe_local", False))
            specs = llm_providers.provider_specs(probe_local=probe)
            out = {"providers": specs, "detected": [s["id"] for s in specs if s.get("detected")]}
            url = str(p.get("url") or "").strip()
            if url:
                out["inferred_provider"] = llm_providers.infer_provider(url)
            return out
        if method == "detect_providers":
            probe = bool(p.get("probe_local", False))
            specs = llm_providers.provider_specs(probe_local=probe)
            url = str(p.get("url") or "").strip()
            return {"providers": specs,
                    "detected": [s["id"] for s in specs if s.get("detected")],
                    "inferred": llm_providers.detect_provider(url) if url else None}
        if method == "detect_models":
            spec, pid, url, api_key = self._provider_request(p)
            if not url:
                raise ValueError("an API link is required")
            dm = llm_providers.detect_models(pid, url, api_key)
            return {"provider": pid, "provider_name": spec["name"], "url": url,
                    "models": dm["models"], "model_source": dm["source"], "source": dm["source"],
                    "error": dm["error"], "key_env": spec.get("key_env", ""),
                    "key_envs": list(spec.get("key_envs") or ()),
                    "key_set": bool(llm_providers.env_key(pid)),
                    "needs_key": bool(spec.get("requires_key"))}
        if method == "mcp_servers":
            from .utilities.mcp_detect import detect_mcp_servers

            return detect_mcp_servers(self.cfg.repo)
        if method == "connect_info":
            spec, pid, url, api_key = self._provider_request(p)
            same = pid == self.provider
            if not url:
                dm = {"models": [], "source": "none", "error": "an API link is required"}
            else:
                dm = llm_providers.detect_models(pid, url, api_key)
            models, err, source = dm["models"], dm["error"], dm["source"]
            model = str(p.get("model") or "").strip()
            if not model:
                if same:
                    model = str(getattr(self.llm, "model", "") or getattr(self.cfg, "model", ""))
                else:
                    default = str(spec.get("default_model") or "")
                    names = {m["name"] for m in models}
                    if default and (not names or default in names or default + ":latest" in names):
                        model = default
                    elif models:
                        model = models[0]["name"]
                    else:
                        model = default
                if not model and models:
                    model = models[0]["name"]
            env_set = bool(llm_providers.env_key(pid))
            return {"provider": pid, "provider_name": spec["name"], "kind": spec["kind"],
                    "link": spec.get("link", ""), "default_model": spec.get("default_model", ""),
                    "url": url, "model": model, "ready": source == "api",
                    "models": models, "error": err, "model_source": source,
                    "key_env": spec.get("key_env", ""), "key_envs": list(spec.get("key_envs") or ()),
                    "key_set": env_set, "has_key": bool(api_key),
                    "needs_key": bool(spec.get("requires_key"))}
        if method == "connect":
            spec, pid, url, api_key = self._provider_request(p)
            same = pid == self.provider
            if not url:
                raise ValueError("an API link is required")
            if spec.get("requires_key") and not api_key:
                envs = spec.get("key_envs") or (spec.get("key_env"),)
                env_name = next((e for e in envs if e), "")
                hint = f"set ${env_name} or paste one" if env_name else "paste one"
                raise ValueError(f"{spec['name']} needs an API key: {hint}")
            model = str(p.get("model") or "").strip()
            if spec["kind"] == "ollama":
                mm = ModelManager(url)
                models, err = mm.list_models()
                if err:
                    raise ValueError(err)
                names = {str(m.get("name") or "") for m in models}
                if not model:
                    preferred = [getattr(self.llm, "model", ""), getattr(self.cfg, "model", "")]
                    for cand in preferred:
                        cand = str(cand or "").strip()
                        if cand and (cand in names or f"{cand}:latest" in names):
                            model = cand
                            break
                    if not model and models:
                        model = str(models[0].get("name") or "").strip()
                if not model:
                    raise ValueError("a model name is required")
                if model not in names and f"{model}:latest" not in names:
                    raise ValueError(f"model {model!r} is not installed on {url}; pull it first")
                self.cfg.ollama_url, self.cfg.model = url, model
                from .llm.client import AnthropicLLM, OllamaLLM, OpenAICompatLLM

                if isinstance(self.llm, (OpenAICompatLLM, AnthropicLLM)):
                    self._swap_llm(OllamaLLM(model, url, self.cfg.num_ctx, self.cfg.embed_model, telemetry=self.tel))
                else:
                    if hasattr(self.llm, "url"):
                        self.llm.url = url
                        self.llm._window_probed = False
                    if hasattr(self.llm, "model"):
                        self.llm.model = model
                self.provider, self.provider_name = "ollama", spec["name"]
                self.api_key, self.active_url = "", url
                load = None
                if p.get("load", True):
                    ld = mm.ensure(model, self.cfg.num_ctx)
                    if (ld.get("ready") and isinstance(ld.get("num_ctx"), int) and not isinstance(ld.get("num_ctx"), bool)
                            and ld["num_ctx"] > 0):
                        self.cfg.num_ctx = ld["num_ctx"]
                        if hasattr(self.llm, "num_ctx"):
                            self.llm.num_ctx = ld["num_ctx"]
                    load = {"ready": bool(ld.get("ready")), "load_s": ld.get("load_s"),
                            "warnings": ld.get("warnings", []), "error": ld.get("error", "")}
                return {"ok": True, "provider": "ollama", "provider_name": spec["name"],
                        "url": url, "model": model, "num_ctx": self.cfg.num_ctx, "load": load}
            if not model:
                # Model detection: prefer the provider default (or current model), else the first
                # live/known model reported by the provider.
                preferred = ""
                if same:
                    preferred = str(getattr(self.llm, "model", "") or getattr(self.cfg, "model", "")).strip()
                if not preferred:
                    preferred = str(spec.get("default_model") or "").strip()
                dm = llm_providers.detect_models(pid, url, api_key)
                names = [m["name"] for m in dm["models"]]
                if preferred and (not names or preferred in names or preferred + ":latest" in names):
                    model = preferred
                elif names:
                    model = names[0]
                else:
                    model = preferred
            if not model:
                raise ValueError("a model name is required")
            new_llm = llm_providers.build_llm(pid, model, url, api_key, self.cfg.num_ctx,
                                              self.cfg.embed_model, telemetry=self.tel)
            self._swap_llm(new_llm)
            self.provider, self.provider_name = pid, spec["name"]
            self.api_key, self.active_url = api_key, url
            self.cfg.model = model
            return {"ok": True, "provider": pid, "provider_name": spec["name"], "url": url,
                    "model": model, "num_ctx": self.cfg.num_ctx, "load": None}
        if method == "load":
            if self.provider != "ollama":
                raise ValueError(f"model loading is only supported for Ollama (active provider: {self.provider_name})")
            return ModelManager(self.cfg.ollama_url).ensure(p.get("model") or self.llm.model, self.cfg.num_ctx)
        if method == "set_mode":
            mode = str(p.get("mode") or "").strip()
            if mode not in ("ask", "auto", "plan"):
                raise ValueError("mode must be ask, auto, or plan")
            self.perms.mode = mode
            return {"ok": True, "mode": mode}
        if method == "permission_allow":
            spec = str(p.get("spec") or "").strip()
            if not spec:
                raise ValueError("a permission rule is required")
            self.perms.add(spec)
            return {"ok": True, "spec": spec}
        if method == "model":
            model = str(p.get("model") or "").strip()
            if not model:
                raise ValueError("a model name is required")
            return self.dispatch("connect", {
                "provider": self.provider, "url": self.active_url,
                "model": model, "api_key": self.api_key,
            })
        if method == "ask":
            ws = self._ws()
            ag = AgentLoop(ws, self.llm, self.reg, self.mem, self.cfg, session=self.session, perms=self.perms,
                           ask_user=self._ask_user, confirm_continue=self._keep_going,
                           editor_call=self._editor_call,
                           on_event=lambda k, d: self.emit("step", {
                               "n": d["step"].n, "tool": d["step"].tool, "ok": d["step"].ok, "summary": d["step"].summary,
                               "output": d["step"].text, "thought": d["step"].thought}) if k == "step" else None)
            res = ag.run(str(p.get("task", "")), editor=self._editor(p.get("editor")))
            return {"answer": res.final, "ok": res.ok, "stopped": res.stopped, "steps": len(res.steps), "patch": res.patch, "session": self.session.id}
        if method == "run":
            from .orchestrator.machine import Orchestrator
            rep = Orchestrator(self.cfg, self.llm, log=lambda m: self.emit("log", {"msg": m})).run(str(p.get("goal", "")))
            return {"ok": rep.ok, "report": rep.to_markdown(), "patch": rep.patch, "patch_path": rep.patch_path}
        if method == "patches":
            return {"patches": [{"id": e.id, "kind": e.kind, "goal": e.goal, "applied": e.applied, "files": e.files} for e in PatchStore(self.cfg, self.ws).entries()]}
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
                return {"ok": False, "message": "no pending sandbox edits to apply", "applied": False,
                        "id": "agent", "commits": len(self._ws().commits)}
            return self._apply_entry(st, e)
        if method == "undo":
            self._ws().undo_all()
            self.session.mark_edits("lost")
            return {"ok": True}
        if method in ("find", "reach", "impact"):
            tool = {"find": "search_code", "reach": "reach", "impact": "impact"}[method]
            args = {"query": p.get("query", "")} if method == "find" else {"symbol": p.get("symbol", "")}
            r = self.reg.call(tool, args, ToolContext(self._ws(), self.mem, self.cfg, self.llm))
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
            return {"ok": False, "message": f"{e.id} was already applied", "applied": True, "id": e.id,
                    "commits": len(self.ws.commits) if self.ws else 0}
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
                    res["message"] += (f"; the agent's pending edits could not be carried over ({info['error']}) "
                                       f"and were saved as {info['saved']}")
            except Exception as exc:
                res.update(refreshed=False)
                res["message"] += f"; destination updated but sandbox refresh failed: {type(exc).__name__}: {exc}"
            self.session.save()
        res["commits"] = len(self.ws.commits) if self.ws else 0
        return res

    def serve(self):
        try:
            self._serve()
        finally:
            if self.ws:
                try:                            # the sandbox is about to go: keep unapplied verified edits
                    saved = PatchStore(self.cfg, self.ws).save_pending_agent(
                        f"unapplied agent edits saved when RPC session {self.session.id} ended")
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
                self.fout.write(json.dumps({"id": None, "error": {"message": "invalid request: expected a JSON object"}}) + "\n")
                self.fout.flush()
                continue
            try:
                res = {"id": req.get("id"), "result": self.dispatch(req.get("method", ""), req.get("params") or {})}
            except Exception as e:
                res = {"id": req.get("id"), "error": {"message": f"{type(e).__name__}: {e}"}}
            self.fout.write(json.dumps(res, default=str) + "\n")
            self.fout.flush()
            if not self.running:
                break
