"""Detect MCP server configurations known to common AI coding tools.

Reads repository-local and user-level MCP config files (VS Code, Claude Code, Claude Desktop,
Cursor, Windsurf, Gemini CLI, Continue, Codex) without starting any server. Environment variable
values are never returned, only their key names.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _load_json(path: Path):
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None


def _server_map(obj) -> dict:
    """Extract {name: server_spec} from the common MCP config shapes."""
    if not isinstance(obj, dict):
        return {}
    out: dict[str, dict] = {}
    for key in ("servers", "mcpServers"):
        val = obj.get(key)
        if isinstance(val, dict):
            for name, spec in val.items():
                if isinstance(spec, dict):
                    out[str(name)] = spec
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict) and item.get("name"):
                    out[str(item["name"])] = item
    mcp = obj.get("mcp")
    if isinstance(mcp, dict) and isinstance(mcp.get("servers"), dict):
        for name, spec in mcp["servers"].items():
            if isinstance(spec, dict):
                out.setdefault(str(name), spec)
    return out


def _entry(name: str, spec: dict, source: Path, scope: str) -> dict:
    command = spec.get("command")
    args_raw = spec.get("args")
    if isinstance(args_raw, list):
        args = [str(a) for a in args_raw]
    elif isinstance(args_raw, str):
        args = [args_raw]
    else:
        args = []
    url = spec.get("url") or spec.get("serverUrl") or spec.get("endpoint") or spec.get("httpUrl")
    transport = spec.get("type") or spec.get("transport")
    if not isinstance(transport, str) or not transport.strip():
        transport = "stdio" if command else "http" if url else "unknown"
    env_value = spec.get("env")
    env = env_value if isinstance(env_value, dict) else {}
    cmdline = " ".join([str(command or ""), *args])
    is_nsoh = "nsoh" in name.lower() or ("nsoh" in cmdline.lower() and "mcp" in cmdline.lower())
    return {
        "name": name,
        "source": str(source),
        "scope": scope,
        "transport": transport.strip().lower(),
        "command": str(command) if command is not None else "",
        "args": args,
        "url": str(url) if url else "",
        "disabled": bool(spec.get("disabled")) or spec.get("enabled") is False,
        "nsoh": is_nsoh,
        "env_keys": sorted(str(k) for k in env),
    }


def _repo_candidates(repo: Path) -> list[Path]:
    return [
        repo / ".vscode" / "mcp.json",
        repo / ".mcp.json",
        repo / ".cursor" / "mcp.json",
        repo / ".windsurf" / "mcp.json",
    ]


def _user_candidates(home: Path) -> list[Path]:
    cands = [
        home / ".cursor" / "mcp.json",
        home / ".codeium" / "windsurf" / "mcp_config.json",
        home / ".gemini" / "settings.json",
        home / ".continue" / "config.json",
        home / ".codex" / "config.toml",
    ]
    claude_dirs = [home / ".config" / "Claude" / "claude_desktop_config.json"]
    if sys.platform == "darwin":
        claude_dirs.insert(0, home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json")
    if os.name == "nt" and os.environ.get("APPDATA"):
        claude_dirs.insert(0, Path(os.environ["APPDATA"]) / "Claude" / "claude_desktop_config.json")
    cands.extend(claude_dirs)
    if os.name == "nt" and os.environ.get("APPDATA"):
        vscode = Path(os.environ["APPDATA"]) / "Code" / "User" / "mcp.json"
    elif sys.platform == "darwin":
        vscode = home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    else:
        vscode = home / ".config" / "Code" / "User" / "mcp.json"
    cands.append(vscode)
    return cands


def _codex_servers(path: Path) -> dict:
    try:
        import tomllib
    except ImportError:
        return {}
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except Exception:
        return {}
    servers = data.get("mcp_servers")
    if not isinstance(servers, dict):
        return {}
    return {str(k): v for k, v in servers.items() if isinstance(v, dict)}


def _matching_project_maps(claude: dict, repo: Path) -> list[dict]:
    out = []
    projects = claude.get("projects")
    if not isinstance(projects, dict):
        return out
    target = str(repo.resolve())
    for key, val in projects.items():
        if not isinstance(val, dict):
            continue
        try:
            same = os.path.realpath(os.path.expanduser(str(key))) == target
        except (OSError, ValueError):
            same = str(key) == target
        if same:
            out.append(val)
    return out


def detect_mcp_servers(repo, home=None) -> dict:
    """Return ``{servers, checked, errors}`` for MCP servers found around ``repo``."""
    repo = Path(repo).resolve()
    home = Path(home).resolve() if home is not None else Path.home()
    servers: list[dict] = []
    checked: list[str] = []
    errors: list[str] = []

    for path in _repo_candidates(repo):
        if not path.exists():
            continue
        checked.append(str(path))
        data = _load_json(path)
        if data is None:
            errors.append(f"{path}: unreadable or invalid JSON")
            continue
        for name, spec in _server_map(data).items():
            servers.append(_entry(name, spec, path, "repo"))

    claude_code = home / ".claude.json"
    if claude_code.exists():
        checked.append(str(claude_code))
        data = _load_json(claude_code)
        if not isinstance(data, dict):
            errors.append(f"{claude_code}: unreadable or invalid JSON")
        else:
            for name, spec in _server_map(data).items():
                servers.append(_entry(name, spec, claude_code, "user"))
            for proj in _matching_project_maps(data, repo):
                for name, spec in _server_map(proj).items():
                    servers.append(_entry(name, spec, claude_code, "project"))

    for path in _user_candidates(home):
        if not path.exists():
            continue
        checked.append(str(path))
        if path.suffix == ".toml":
            for name, spec in _codex_servers(path).items():
                servers.append(_entry(name, spec, path, "user"))
            continue
        data = _load_json(path)
        if data is None:
            errors.append(f"{path}: unreadable or invalid JSON")
            continue
        for name, spec in _server_map(data).items():
            servers.append(_entry(name, spec, path, "user"))

    return {"servers": servers, "checked": checked, "errors": errors}
