# NSOH for VS Code

Two ways to connect VS Code to the harness (use either or both):

## A. MCP server (works with Copilot agent mode, Claude Code, Continue, Cursor)
Copy `.vscode/mcp.json` into your project's `.vscode/` folder (or run **MCP: Add Server** -> command `nsoh --repo ${workspaceFolder} mcp`).
Any MCP-capable agent in VS Code then gets NSOH's structural tools (symbol search, callers/callees, reachability,
impact, structured retrieval, README-drift check ...) plus `nsoh_ask`, which delegates a task to your local model
(edits happen in a sandbox, never in your working tree). Use `mcp --tools-only` to expose only the structural tools.

## B. Extension (status-bar metrics, commands, patch review)
Run from source: open this folder in VS Code, press F5 (Extension Development Host). To package: `npx @vscode/vsce package`.
Needs `nsoh` on PATH (`pip install -e .` in the harness repo) or set `nsoh.command`.
Commands (Ctrl/Cmd+Shift+P): Ask Agent (Ctrl+Alt+N), Ask About Selection (sends selection + diagnostics),
Run Verified Task, Show Status & Metrics, Show Sandbox Patch, Apply Verified Edits, Discard Sandbox Edits.
The status bar shows live `model · tok/s · ctx %`; hover for the full per-call line.
