# NSOH TUI (Go)

Small terminal UI for NSOH built with Bubble Tea + Lip Gloss + Bubbles + Huh.

It talks to the Python backend over `nsoh rpc` (JSON-lines over stdio), so the Python harness stays the backend/source of truth.

## Run

From the repo root (with `nsoh` installed / available):

```bash
cd tui
go run . --cmd nsoh
```

Or point at a specific command:

```bash
go run . --cmd ../.venv/bin/nsoh
```

Or from the repo root:

```bash
./nsoh.sh connect      # launch and open the provider picker
./nsoh.sh              # launch normally
```

## Keys / commands

- Type a question and press Enter → `ask`
- `/run <goal>` → full verified pipeline
- `/model` → switch the model on the current provider (`huh` select)
  - `/model <name>` → switch directly
- `/connect` → pick a provider (`huh` select), confirm/edit its API link (and key if needed), then pick a model:
  - Ollama (local native API, with warm-load)
  - OpenAI, OpenRouter, Anthropic (Claude), Google Gemini, Groq, DeepSeek, Mistral, Together AI, xAI (Grok)
  - LM Studio (local) and any Custom OpenAI-compatible base URL
  - `/connect <provider>` → jump straight to that provider's link form
  - `/connect <url>` → infer the provider from the link and fetch its models
  - `/connect <model>` → connect directly on the current provider
- API keys are read from the provider's env var (`OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `DEEPSEEK_API_KEY`, `MISTRAL_API_KEY`, `TOGETHER_API_KEY`, `XAI_API_KEY`) or pasted into the form; keys stay in memory for the session and are never written to disk.
- The provider/link/model selection is session-scoped; `/status` and the panel show the active provider, model, and API link.
- `/mcp` → list detected MCP servers/configs (VS Code, Claude Code/Desktop, Cursor, Windsurf, Gemini, Continue, Codex)
- `/theme` → pick a theme (`nsoh`, `dracula`, `tokyo`, `catppuccin`, `gruvbox`, `nord`, `light`, `mono`); saved to `~/.config/nsoh/tui.json`
  - `/theme <name>` → apply directly
  - `--theme <name>` or `NSOH_THEME` overrides at launch
- `/status` → refresh backend status (provider, model, directory, API link, permissions, MCP count)
- `/patch` → show sandbox patch
- `/apply` → apply verified edits (confirmation via `huh`)
- `/undo` → discard sandbox edits
- `/help` or `?` → show all commands/shortcuts
- `/quit` or `ctrl+c` → exit

Answers and run reports are rendered as Markdown with `glamour`; provider/model selection, connection, and theme picking use `huh` selects/inputs. Hosted providers use the OpenAI-compatible `/chat/completions` API (Anthropic uses its native `/messages` API); Ollama keeps its native API so model pull/load/context behavior is unchanged.
