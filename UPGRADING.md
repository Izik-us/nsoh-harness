# Upgrading to v0.4.0 (from v0.3.x)

**Fastest: run the update script** (it contains the patch, backs up what it changes, applies it, reinstalls, runs the tests):
```bash
cd /path/to/nsoh-harness          # the folder that contains pyproject.toml and the nsoh/ package
python update_nsoh.py             # --check = dry run, --no-tests = skip pytest, --force = overwrite changed files even if you edited them
nsoh --version                    # nsoh 0.4.0   (pip list also shows nsoh 0.4.0)
```
Manual alternative: `git apply --whitespace=nowarn nsoh-0.3-to-0.4.patch`, then `pip install -e .[dev]`.
Your `.nsoh/` data (constitution, index, episodes, notes, ledger, sessions, permissions) stays valid. New files appear there:
`symbolbook.json`, `toolbook.json`, `skills.json`, `evidence.db`. The first v0.4 launch bootstraps the tool playbook from your old sessions;
`nsoh learn` does it explicitly.

---

# Upgrading from v0.1/v0.2 to v0.3

Pure Python, zero runtime dependencies, so an upgrade is "replace the folder".

```bash
# 1. keep a backup of the old harness (and any edits you made to it)
mv ~/path/to/nsoh-harness ~/path/to/nsoh-harness.old      # use your real folder name

# 2. unpack the new one in its place
unzip nsoh-harness-v0.3.zip -d ~/path/to/                  # creates ~/path/to/nsoh/
mv ~/path/to/nsoh ~/path/to/nsoh-harness

# 3. reinstall (editable) so the `nsoh` command points at the new code
cd ~/path/to/nsoh-harness
pip uninstall -y nsoh
pip install -e .[dev]

# 4. smoke test — no Ollama needed
python -m pytest -q          # expect 75 passed
nsoh demo --fast             # the new terminal UI end to end

# 5. use it on CHIMERA
cd /path/to/psc-chimera
nsoh doctor
nsoh                         # new session   (nsoh -c to continue the last one)
```

## Your data is kept
`.nsoh/` inside CHIMERA (constitution, contracts, index, episodes, notes, config) is compatible and untouched.
New files appear there: `ledger.json` (persistent facts/relationships), `sessions/`, `permissions.json`.
`.nsoh/runs/*/patch.diff` from older `/run`s show up in `/run-history` automatically.

## If you customised the old harness
`diff -ru nsoh-harness.old/nsoh nsoh-harness/nsoh` shows what differs. Files you most likely touched and what changed in them:
`config.py` (+shell_timeout, extend_steps, max_also, loop_limit, invalid_limit), `profiles/chimera/*` (unchanged),
`repl.py`, `agent.py`, `tools/builtin.py` (rewritten/extended).

## Safety defaults worth knowing
* Mode starts as `ask`: read-only shell commands in the disposable sandbox run; commands against the real repo, mutating commands, `python_eval`, and `run_tests` ask for approval. `--allow-all-tools` / `/mode auto` removes the prompts. `--plan` is read-only.
* Nothing touches your real repo until `/apply` / `nsoh apply-run` (the one exception: an *approved* `shell(where=repo)` command, or your own `!cmd`).
