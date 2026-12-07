# NSOH — Dynamic Neuro-Symbolic Orchestration Harness

Makes a small local model (e.g. `gemma4:12b` via Ollama) productive on a large repository by never showing it the
repository. Symbolic components own *retrieval, control flow, and truth*; the model only fills typed slots.

```
goal ─▶ PLAN ─▶ LOCALIZE ─▶ PACK ─▶ PROPOSE (best-of-N) ─▶ VERIFY ─┬─▶ DONE  (committed in sandbox, patch exported)
         │         │          │         │                      │    ├─▶ REPAIR   (compressed verifier feedback)
   hybrid retrieval + graph   │   schema-constrained edits     │    ├─▶ RETRY    (resample, temperature ladder)
   grounds every model-named  │   (search/replace, atomic)     │    ├─▶ WIDEN    (more verified context / resolve `needs`)
   file/symbol against index  │                                │    ├─▶ DECOMPOSE(split by symbol, recurse once)
                    budgeted ContextPack                  verifier stack  └─▶ ESCALATE (handoff dossier for human/bigger model)
                                                      syntax→scope→lint→graph→tests→contracts
```

## Quick start
```bash
pip install -e .[dev]
cd /path/to/psc-chimera
nsoh init --profile chimera     # constitution + contract scripts into .nsoh/
nsoh doctor                     # git / pytest / ruff / ollama / model
nsoh baseline                   # record currently-failing tests as tolerated known_failures (weights/network)
nsoh index && nsoh map --budget 1200
nsoh reach CHIMERAFold          # production-reachable | test-only | unreachable (+ path)
nsoh dead                       # unreachable / test-only candidates
nsoh impact CanonicalCHIMERAv2.freeze_pretrained
nsoh spec-diff                  # README quick-start & claims vs. actual signatures
nsoh run "make count_frozen() ignore buffers" --samples 3   # patch is exported, not applied
nsoh run "…" --apply            # apply the verified patch to the working tree
```

## Layers
| Layer | Modules | Role |
|---|---|---|
| Symbolic brain | `index/` | AST symbols, import-aware call/ref graph, aliases, PageRank repo map, reachability, spec-drift |
| Retrieval | `retrieval/` | BM25 over identifier-aware docs (+ optional Ollama embeddings, RRF), budgeted `Packer` |
| Orchestration | `orchestrator/` | explicit FSM (`state.py`), pure-function `router.py`, decomposer grounded by the index |
| Patching | `patching/` | search/replace with whitespace-tolerant matching + closest-match hints; disposable git sandbox |
| Verification | `verify/` | syntax, scope (files/lines/removed public symbols), ruff on changed lines, **signature-break vs callers**, impacted tests (strict; `known_failures` allow-list from `nsoh baseline`), project contracts |
| Memory | `memory/` | constitution (invariants/protected paths/contracts), episodic failure log (no repeated dead-end patches) |
| Integration | `zenith.py` | `CodexEngine.submit()` for CODEX, `CodexEngine.gate()` as the Action Gate |

## Design rules
1. `num_ctx` defaults to 60,000; the interactive agent reserves 3,000 tokens for generation. Batch orchestration uses a separate `pack_budget` default of 45,000. Both prompt-fitting paths use a character-based token estimate, not the model's tokenizer, so treat them as estimates rather than hard guarantees.
2. Every symbol/file the model names is grounded against the index; hallucinations are dropped.
3. Control flow is code. The router is a pure function of observable signals (`orchestrator/router.py`).
4. The verifier is the reward: N samples are executed in the sandbox; the smallest passing diff wins.
5. Repeated identical failure means missing context ⇒ WIDEN, not "try harder".
6. A patch accepted without a passing test or contract is labeled WEAK; a skipped required check cannot satisfy the verification gate.
7. Constitution contract commands are executable code. Review every contracts[].cmd entry in .nsoh/constitution.json before running NSOH on an unfamiliar repository; those commands run during verification and may execute project code.

## Honest limits (Mk1 core)
* Python remains the full reference index. JavaScript/TypeScript/C/C++/MATLAB adapters provide lightweight syntax, symbol, diagnostics, and runtime capabilities; call resolution and cross-language semantics are heuristic or unavailable.
* Contracts that need `torch` (CHIMERA profile) skip with exit code 77 when torch is missing.
* Sandbox is a private copy with its own git history; files > 3 MB are not copied (reported in the run notes).
* Sequential sample evaluation; parallel worktrees are a straightforward extension.


---
# Mk2 — agent harness layer

## Interfaces
```bash
nsoh                      # interactive terminal agent (same as `nsoh chat`); warms the model, shows live metrics
nsoh models list|pull|load|unload|info [name]     # model loading system (Ollama): pull w/ progress, warm-load w/ keep_alive
nsoh mcp [--tools-only]   # MCP stdio server -> VS Code Copilot agent mode / Claude Code / Continue / Cursor
nsoh rpc                  # JSON-lines server used by the VS Code extension (vscode-extension/)
nsoh run "goal"           # batch pipeline: plan -> verify -> patch, prints a metrics report at the end
```
Terminal: free text goes to the agent (live step trace, per-call `⏱ ttft / tok/s / ctx%`, status footer with model
state, GPU residency, context bar, throughput). `/help` lists slash commands: `/status /ctx /metrics /tools /find /map
/reach /impact /graph /facts /memory /remember /run /chat /diff /apply /undo /focus /model /models /load /unload /pull /set`.

## What the agent layer adds
| Piece | Module | Idea |
|---|---|---|
| Metrics | `telemetry.py` | Ollama-reported per-request tokens, timing and context occupancy; `ctx(session)` is cumulative prompt + generation tokens for the selected session. The configured/active window denominator and estimated preflight budget are distinct. |
| Model loading | `models.py` | reachable -> installed (opt. pull) -> inspect (family/quant/max ctx) -> warm-load at the planned `num_ctx` |
| Tool calling | `tools/`, `agent.py` | 18 typed tools; calls decoded under a JSON schema so ANY model works (no native tool-calling needed); loop guard; invalid-JSON guard; stateless re-prompt with automatic context compaction |
| Verified editing as a tool | `tools/builtin.py::edit` | the model gets the verifier stack's verdict as the tool result, then repairs; failures roll back |
| Structured RAG | `retrieval/structured.py` | typed retrieval plans -> symbol cards with provenance; model-named symbols grounded against the index; GraphRAG-style communities for global questions |
| Dynamic Graph-of-Thought | `reasoning/got.py` | harness-owned hypothesis/evidence graph: focus selection, evidence must cite a tool step, refutation cascades, near-duplicate merge, node budget |
| Tiered memory | `memory/` | working (fact ledger; facts go STALE when their files change), episodic (attempts), semantic (notes), constitution (rules) |
| Workspace | `workspace.py` | one sandboxed, indexed, verifiable view shared by REPL / agent / MCP / RPC |

## VS Code
See `vscode-extension/README.md`: (A) MCP server config, (B) extension with status-bar metrics and commands.

## Honest limits (Mk2)
* Tested with a scripted model and a fake Ollama server; never against a live gemma4. Prompt wording, step schema and
  sampling will need tuning on real outputs.
* The VS Code extension was exercised only against a mocked `vscode` API (spawn, JSON-line protocol, status bar, commands);
  it has not been loaded into a real VS Code window. There is no webview chat panel and no mid-run cancel yet.
* Static call resolution drops ambiguous names (e.g. a method defined in 4+ classes), so `impact`/`find_callers` can under-report.
* `python_eval`, `run_tests`, `execute_notebook`, `execute_language`, and `shell` execute in the sandbox copy by default (not your tree) but are not security-isolated.
* Runtime input uses one shared NSOH input broker. Python input()/getpass, live Jupyter kernel input_request messages, pytest prompts, and flushed terminal prompts from shell/polyglot processes can be answered by the agent only when the exact value is unambiguous from the task and code; otherwise NSOH asks the user. Credentials and confirmation/destructive prompts are always human-only. Explicit notebook input_values remains available for deterministic runs.
* Generic shell/polyglot prompt detection requires the child process to flush a recognizable prompt. Hidden stdin reads, raw terminal control sequences, full-screen TUIs, and arbitrary sys.stdin/file-descriptor reads are not guaranteed to be brokerable.
* Not built yet: symbol-addressed edits / codemods, test-first repro + fault localization, parallel verifier-guided search,
  skill library, LoRA flywheel, `nsoh bench` (history-mined evals).

---

# Mk3 — continuing sessions, terminal access, live UI, shared patch layer

## What changed and why

| Area | Before (Mk2) | Now (Mk3) |
|---|---|---|
| **Memory across messages** | every message started with a blank graph/history; only a task-keyed fact list survived in RAM | one **session** carries the conversation digest, the reasoning graph (hypotheses, refutations, evidence) and every step in full; the **fact + relationship ledger is persisted** to `.nsoh/ledger.json` and re-verified against the call graph after edits (a relation `A uses B` survives an edit if the edge still exists). `nsoh -c` / `/resume` bring it back after a restart |
| **Loop logic** | an identical call was refused forever (even `run_tests` after an edit!), 3 strikes ended the run, 14 turns hard stop in the REPL | repeats are judged against *state*: the same call after something changed is fine; a true repeat is answered from cache with a nudge; the run stops only after `loop_limit` (5) consecutive no-progress repeats. Step limit is soft: you are asked "keep going?" (+20). Invalid replies don't eat the step budget and get a corrective note; a dead Ollama stops after 2 tries instead of burning the whole budget |
| **Tools** | read-only toolbox + `edit` + `run_tests` | + `shell` (sandbox or your real repo), `write_file`, `list_dir`, `find_files`, `ask_user`, `recall_step`; `read_file` windows up to 400 lines, `grep` 80 hits; `also` lets one model turn batch up to 3 read-only calls |
| **Terminal access** | none | Copilot-CLI style: `!cmd` for you; `shell` tool for the agent with **ask / auto / plan** modes, allow/deny patterns, read-only auto-approval only in the sandbox, repo-shell approval, hard-deny list (`rm -rf /`, `mkfs`, fork bombs, `sudo`…). Shell-made file changes in the sandbox are **verified or rolled back** like edits |
| **Truncation** | thoughts 110 chars, results 110 chars, args 50 chars in the terminal | **none** in the terminal: full thoughts (streamed live), full tool args (edits shown as -/+ blocks), full results, full diffs, full test output. Only the *model's* 8k window view is bounded — full output is stored and `recall_step(n)` / `/expand n` read it back |
| **UI** | static trace | live spinner with elapsed time and tok/s, thoughts streamed as they are generated, graph activity (`◇ hypothesis`, `＋ supports`, `✕ refuted`), coloured diffs, permission prompt boxes, tips, tab-completion for `/commands` and `@files`, `\` line continuation, Ctrl-C keeps your progress |
| **`/run` ↔ `/apply`** | `/run` patches were saved to `.nsoh/runs/<id>/patch.diff` but `/apply` only knew the agent sandbox | one **patch layer** (`nsoh/patches.py`) lists both; `/diff`, `/apply`, `/patches`, `/run-history`, `/run-diff <id>`, `/run-apply <id>`; `nsoh runs` and `nsoh apply-run <id>` from the shell. `/apply` always `git apply --check`s first and never guesses between two pending patches |
| **Prompt layout** | volatile blocks first | stable-first (system + tools + **project rules/constitution**, conversation, task, history, then facts and the volatile graph) so Ollama's prompt cache can reuse more of the prefix between steps. The constitution invariants now actually reach the agent loop |

Try it without Ollama: `nsoh demo` (real harness, scripted model; timings simulated).

## Patch workflow
```
/run <goal>          # verified patch registered as run <id>
/run-history         # all verified run patches
/diff                # (one pending patch -> its diff; several -> a list, then /diff <id>)
/apply               # (one pending -> applied after git apply --check; several -> asks for an id)
/run-apply <id>      # same, explicit
nsoh apply-run <id> [--diff|--check]    # outside the REPL
```

## Command quick reference
`!<cmd>` · `@file[:a-b]` · `/mode ask|auto|plan` · `/allow` `/deny` `/permissions` · `/steps` · `/sessions` `/resume` `/new` `/compact` `/share` `/expand` ·
`/diff` `/apply` `/undo` `/patches` · `/run` `/run-history` `/run-diff` `/run-apply` · `/sync` `/cwd` · `/facts` `/forget` · `/help`.
CLI: `nsoh -c` · `nsoh --resume [id]` · `--allow-all-tools` · `--allow-tool 'shell(git:*)'` · `--deny-tool 'shell(rm)'` · `--plan` · `--max-steps N` · `--no-color`.

## Honest limits (Mk3)
* Verified only against the scripted model and the 75-test suite; the live Ollama path (token streaming of the `thought` field, spinner timing at CPU speeds) was exercised through a pseudo-terminal with the scripted model, **not** against a real gemma4 on your machine. Expect to tune.
* The thought is streamed only if the model emits `"thought"` first (the schema order); otherwise it is printed after the reply.
* `shell` on `where=sandbox` is a disposable copy, not a security boundary: an approved command can still touch absolute paths. Approval prompts are the boundary; the hard-deny list is a backstop, not a sandbox.
* Relations are re-verified against the *static* call graph; dynamic dispatch is invisible to it.
* `/run` and the agent still use separate sandboxes by design; the patch layer moves *verified patches* between them rather than merging the sandboxes. A patch made against an older repo state can fail `git apply --check` — NSOH reports it instead of forcing it.


---

# Mk4 - evidence-preserving context (APCM), universal encodings, grounded tool use, self-improvement

## What changed and why
| Problem seen in Mk3 | Mk4 answer | Where |
|---|---|---|
| `UnicodeEncodeError: 'charmap' codec can't encode character '\u2248'` on any tool/step (Windows cp1252: bare `write_text()`, `open()`, `print()`, `subprocess(text=True)`) | One text-I/O layer. Files are read with per-file detection (BOM, PEP 263 cookie, UTF-8, BOM-less UTF-16, optional charset-normalizer/chardet, ANSI/OEM pages, cp1252, latin-1) and written back in **their own** encoding, BOM and CRLF/LF. Output streams never raise (errors=replace, redirected streams become UTF-8, legacy consoles get an ASCII glyph fallback). Subprocess bytes are decoded with the same chain; patches travel byte-exact. State files are always UTF-8. | `nsoh/textio.py` |
| `read_symbol("nsoh.tools.builtin.list_dir")` -> "not a symbol" -> same mistake again | One resolver (ids, qualnames, bare names, `file:name`, dotted import paths, partial module paths, near-miss typos, homonyms ranked by call count). The tool says what it corrected; failures list the nearest REAL symbols; modules are explained. The valid-symbol list and every successful correction persist in `.nsoh/symbolbook.json`. New tool `list_symbols`; `repo_map(budget=...)` up to 3000 tokens. | `nsoh/symbolbook.py`, `index/store.py` |
| The model had to guess how to call 24 tools | System prompt = output contract + mission lock + 8-phase workflow + naming rules + evidence rules + worked examples; tools grouped by phase with argument examples (proven ones from this repo once learned); `tool_help(tool)`; **per-tool decoding schema** so unknown tools/arguments cannot be emitted (auto-falls back to the loose schema if the server rejects it). | `nsoh/prompting.py` |
| Tools failed on wrong argument names / Windows paths | ToolBook: alias normalisation (`file_path`->`path`, `symbol_name`->`symbol`), path/symbol cleaning, per-tool stats, proven argument examples, recurring pitfalls -> a TOOL PLAYBOOK in the prompt. | `nsoh/toolbook.py` |
| Context compression silently destroyed evidence (peer review) | **APCM**: immutable evidence store (every tool output, verifier log, feedback; ids `E17`, paged retrieval); prompts assembled from prioritised sections with explicit shrink levels and a **CONTEXT MANIFEST** (what is hidden + the call that fetches it); no blind `clip_mid`; oversized functions are *windowed by relevance* with every elided range addressable (`read_symbol(sym, part=N)`); repair feedback sized from the window actually left, head+tail kept, full text stored; `/compact` archives instead of deleting; `recall_step` pages through long outputs. | `nsoh/apcm.py`, `agent.py`, `retrieval/packer.py`, `orchestrator/machine.py` |
| The model edited code it never read, or declared victory untested | Deterministic controller outside the model: task policy (debug/edit/refactor/explain/+math), EVIDENCE STATUS shown each step, **read-before-edit gate**, finish gate (tests after an edit). | `apcm.py` (`Sufficiency`), `agent.py` |
| Knowledge died with each session | `nsoh learn` / first launch: replay past sessions into the ToolBook, distil verified turns into reusable **recipes** (skill library), save repeated pitfalls as lesson notes. Itemised and incremental (ACE-style grow-and-refine), no model calls. | `learn.py`, `skills.py` |

New REPL commands: `/playbook` `/evidence <id> [page]` `/symbols [path] [query]` `/learn`. New CLI: `nsoh learn`.
New config keys: `gen_reserve`, `require_read_before_edit`, `strict_schema`, `use_skills` (see `/set`).

## Other fixes
* Contracts verifier built `PYTHONPATH` with `:` (breaks on Windows) -> `os.pathsep`.
* Sandbox git: `core.quotepath=false`, `autocrlf=false` (unicode file names and CRLF files stay intact).
* Edits now match CRLF files (the model's `\n` search text) and preserve CRLF/encoding on write.

## Honest limits (Mk4)
* Verified against the scripted model, a fake Ollama server and 113 tests (including a simulated Windows cp1252/ASCII-locale run that reproduces the original crash on Mk3). **Not run against a live gemma4 on your machine.**
* The per-tool decoding schema relies on the server's JSON-schema-to-grammar support; if Ollama rejects it (HTTP 4xx/5xx) the agent degrades to the loose schema and says so. `/set strict_schema false` disables it.
* Prompt budgets use a character-based estimate (`len(text) / 3.4`), not an exact model tokenizer; Ollama's prompt token count is available only after a request.
* Static call resolution is still heuristic; windows/relevance scoring are lexical, not semantic.
* Jupyter execution setup: notebook editing and parsing do not require Jupyter, but executing notebooks does. Install the optional runtime with `python -m pip install ".[notebook]"` from the NSOH repository using the same Python environment that launches NSOH. This installs Jupyter, nbconvert, nbclient, nbformat, jupyter_client, and ipykernel. If a Python kernel is not registered, run `python -m ipykernel install --user --name python3 --display-name "Python 3"`. NSOH invokes Jupyter as `<active-python> -m jupyter`, avoiding reliance on a Windows `jupyter.exe` PATH shim. On Windows, execution remains permission-gated but reports `policy-only`: NSOH does not claim OS-level filesystem isolation there.
* Adapter support: Python reference adapter plus JavaScript, TypeScript, C, C++, MATLAB/Octave, and Jupyter JSON/cell editing adapters. The shared index now discovers JavaScript, TypeScript, C, C++, MATLAB/Octave, and Jupyter files through the adapter registry and exposes adapter-derived symbols through the agent's `language_symbols` tool. `language_dependencies` reports best-effort local import/include edges and labels every edge heuristic; these edges are not part of the Python AST call graph and are not authoritative semantic resolution. `language_diagnostics` checks proposed buffers with Node, TypeScript, C/C++ compilers, or MATLAB `checkcode` when available; Octave is deliberately not treated as a static diagnostics backend because `source()` executes code. `format_language` returns formatted C/C++ text without writing it. `execute_language` routes JavaScript, TypeScript, C, C++, and MATLAB/Octave execution through NSOH's permission-gated sandbox shell and configured isolation wrapper; flushed prompts use the shared input broker. Jupyter notebooks expose metadata-preserving cell edits through `edit_notebook_cell`; live execution uses the Jupyter stdin channel (input_request/input_reply) so input survives across cells and kernels. These adapters use lightweight syntax/symbol analysis, not full semantic parsers; Python remains the reference semantic index.
* Common credential and local-data paths (`.env*`, `.aws/`, private keys, local databases, etc.) are excluded from sandbox copies, indexing, and file tools. Add patterns in `.nsoh/constitution.json` under `sensitive_excludes`; defaults remain enabled. On Linux, Bubblewrap/Firejail can provide OS-level mount/network isolation when installed. macOS can use `sandbox-exec`; Windows and systems without an isolation backend use explicit policy-only mode. Approved shell commands can access real repositories only when `where=repo` is allowed, and auto mode allows code execution.
* `python_eval` and `run_tests` require execution permission at the tool boundary. In ask mode they need approval; auto mode intentionally allows them. This does not isolate code from the host.
* Not built: on-the-fly tool creation (Live-SWE-agent style), test-first fault localisation, parallel verifier-guided search, LoRA flywheel.

### Repository trust and remote models

Project-level .nsoh/config.json is untrusted configuration, not a trusted permissions file. Persistent shell allow/deny rules live in the current user's NSOH configuration directory and are keyed by the resolved repository path. A non-loopback model URL requires explicit approval in an interactive session; approval is tied to that repository and exact URL. RPC/MCP and non-interactive model calls fail closed until that approval exists.
