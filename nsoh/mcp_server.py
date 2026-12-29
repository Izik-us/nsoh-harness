"""MCP server (stdio, newline-delimited JSON-RPC 2.0): exposes NSOH's structural tools to VS Code Copilot agent mode,
Claude Code, Continue, Cursor... plus `nsoh_ask`, which delegates a task to the local-model agent."""
from __future__ import annotations

import json
import sys

from . import __version__
from .core.agent import AgentLoop
from .core.workspace import Workspace
from .memory.manager import MemoryManager
from .tools.builtin import default_registry
from .tools.registry import ToolContext
from .utilities.permissions import Permissions
from .utilities.textio import setup_stdio


class McpServer:
    def __init__(self, cfg, llm=None, fin=None, fout=None):
        self.cfg, self.llm = cfg, llm
        if fin is None and fout is None:
            setup_stdio()                       # JSON-lines over pipes are UTF-8, never the Windows ANSI page
        self.fin, self.fout = fin or sys.stdin, fout or sys.stdout
        self.reg, self.ws, self.mem = default_registry(), None, MemoryManager(cfg)
        self.exposed = [n for n, t in self.reg.tools.items() if t.readonly and not t.local_only]

    def _ctx(self) -> ToolContext:
        if self.ws is None:
            self.ws = Workspace(self.cfg, self.llm)
        return ToolContext(self.ws, self.mem, self.cfg, self.llm)

    def tool_list(self) -> list[dict]:
        tools = [{"name": n, "description": self.reg.tools[n].description, "inputSchema": self.reg.tools[n].json_schema()} for n in self.exposed]
        if self.llm is not None:
            tools.append({"name": "nsoh_ask", "description": "Delegate a coding task/question to the local-model NSOH agent (verified edits happen in a sandbox, never in your tree).",
                          "inputSchema": {"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]}})
        return tools

    def call(self, name: str, args: dict) -> tuple[str, bool]:
        if name == "nsoh_ask" and self.llm is not None:
            ctx = self._ctx()
            res = AgentLoop(ctx.ws, self.llm, self.reg, self.mem, self.cfg, perms=Permissions(None, mode="ask")).run(str(args.get("task", "")))
            return res.final + (f"\n\n[sandbox patch: {len(res.patch.splitlines())} lines; saved under .nsoh/runs/ when this MCP session ends, then `nsoh apply-run` applies it]" if res.patch else ""), not res.ok
        if name not in self.exposed:
            return f"unknown or non-exposed tool {name!r}", True
        r = self.reg.call(name, args, self._ctx(), 6000)
        return r.output, not r.ok

    def handle(self, m: dict) -> dict | None:
        mid, method = m.get("id"), m.get("method", "")
        if method == "initialize":
            ver = (m.get("params") or {}).get("protocolVersion", "2024-11-05")
            return {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": ver, "capabilities": {"tools": {}},
                                                            "serverInfo": {"name": "nsoh", "version": __version__}}}
        if method.startswith("notifications/") or mid is None:
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": mid, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": mid, "result": {"tools": self.tool_list()}}
        if method == "tools/call":
            p = m.get("params") or {}
            try:
                text, err = self.call(p.get("name", ""), p.get("arguments") or {})
            except Exception as e:
                text, err = f"{type(e).__name__}: {e}", True
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}], "isError": err}}
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}

    def serve(self):
        try:
            for line in self.fin:
                if not line.strip():
                    continue
                try:
                    m = json.loads(line)
                except json.JSONDecodeError:
                    resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
                else:
                    if not isinstance(m, dict) or not isinstance(m.get("method", ""), str):
                        resp = {"jsonrpc": "2.0", "id": m.get("id") if isinstance(m, dict) else None,
                                "error": {"code": -32600, "message": "invalid request: expected a JSON-RPC object"}}
                    else:
                        try:
                            resp = self.handle(m)
                        except Exception as e:
                            resp = {"jsonrpc": "2.0", "id": m.get("id"),
                                    "error": {"code": -32603, "message": f"internal error: {type(e).__name__}: {e}"}}
                if resp is not None:
                    self.fout.write(json.dumps(resp) + "\n")
                    self.fout.flush()
        finally:
            self.close()

    def close(self):
        """Remove the sandbox (and close the index and evidence store) however the session ends."""
        if self.ws is not None:
            try:                                # unapplied verified edits from nsoh_ask are kept under runs/
                from .patches import PatchStore
                PatchStore(self.cfg, self.ws).save_pending_agent("unapplied agent edits saved when the MCP session ended")
            except Exception:
                pass
            self.ws.close()                     # idempotent
