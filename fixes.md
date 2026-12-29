# NSOH fix instructions

This file lists the defects found in an audit of `nsoh-harness` and gives step-by-step instructions for fixing each one. It contains instructions only: no code and no patches.

## How to use this file

- All paths are relative to the repository root, `nsoh-harness/`.
- Line numbers refer to commit `e07af71` (main, 4 December 2026). They will drift as fixes land; the function names will not. See "Status against current main" below for what has moved since.
- Work through the parts in order. Part 1 is the most urgent. Inside a part, items are ordered by severity.
- For every item, follow the same routine:
  1. Write a test that reproduces the problem and fails.
  2. Make the change described in the steps.
  3. Confirm the new test passes and the whole suite still passes.
- Each item carries an evidence tag:
  - **Reproduced** means the failure was observed by running the code in a scratch repository.
  - **From reading** means it was inferred from the source. Confirm it with a failing test before changing anything.
- The audit ran on Linux with Python 3.14, git 2.53 and Bubblewrap installed. Nothing was run against a live Ollama server, on Windows, on macOS, or on Python 3.10 to 3.12.

## Status against current main

The audit was written against `e07af71`. Main has since moved to `1a47b19` (32 commits, the cross-runtime input broker work). The items below were re-run against `1a47b19` on 5 December 2026.

Still reproduces unchanged:

- 1.1 (edits inside `.git`), 1.2 (apply reports success with no change), 1.3 and 1.4 (classifier and rule matching), 1.7 (hard-deny list).
- 2.1 (no-op edit), 2.3 (skipped tests count as passed), 2.5 (signature guard).
- 3.1 (pytest through the agent's shell tool still crashes under Bubblewrap), 3.2 (memory), 3.3 (sandbox leak).
- 4.1 (graph recursion).
- 11.2 and 11.7 (patch files, version numbers and README counts are unchanged).

Changed by the new commits; read these notes before starting the item:

- **3.1:** `nsoh/utilities/isolation.py` is untouched, so the argument order problem remains. Two things changed around it. The shell runner now feeds standard input through a pipe, so it no longer depends on the null device for that. The test and contract verifiers now call the shell runner with isolation turned off, so verification no longer goes through the wrapper. The agent's own shell tool still does. The shell runner already has an isolation switch; build step 3 on that parameter.
- **3.2:** the shell runner gained a second read path, used when an input handler is attached, which reads one byte at a time into an unbounded buffer. Apply the cap to both paths.
- **2.2 and 2.3:** the test verifier now runs pytest through the shell runner. The stop-on-first-failure option is still passed.
- **Part 9:** notebook execution was reworked and now has a second, client-based path for live input. Items 9.1 to 9.3 were not re-run. Confirm each against the new code before fixing it.
- **Part 12, item 20:** `nsoh/core/input_broker.py` was restructured. Confirm the timeout behaviour again before changing it.
- **Line numbers** have shifted in `nsoh/utilities/shell.py`, `nsoh/verify/checks.py`, `nsoh/tools/builtin.py`, `nsoh/adapters/notebook.py`, `nsoh/adapters/python_adapter.py`, `nsoh/core/input_broker.py`, `nsoh/core/workspace.py`, `nsoh/zenith.py` and `nsoh/orchestrator/machine.py`. Find the code by function name in those files.

Not re-run: everything not listed above. Those items touch files the new commits did not change, except where noted.

The suite on `1a47b19` gives 255 passed and 6 skipped.

## Contents

1. Approval boundary and lost work
2. Verification integrity
3. Sandbox and shell runtime
4. Crashes and a stuck agent
5. Index, retrieval and model client
6. REPL and CLI
7. State across sessions
8. Editing and encoding
9. Notebooks
10. Language adapters
11. Updater, extension, CI, docs and repository hygiene
12. Small fixes

---

## Part 1. Approval boundary and lost work

### 1.1 Edit tools can write inside `.git` and run commands without approval

- **Where:** `nsoh/patching/edits.py` (`_safe_path`, about line 55); `nsoh/tools/builtin.py` (`_workspace_path`, about line 46); `nsoh/patching/sandbox.py` (`_git`).
- **Evidence:** Reproduced.
- **Problem:** The path check only confirms the target is inside the sandbox. The sandbox's own `.git` directory is inside it, so an edit to `.git/config` is accepted. Setting the file-system-monitor option there makes git run an arbitrary command on its next invocation. This happened in ask mode with no approver attached, while the `shell` tool was correctly refused.

Steps:

1. In `_safe_path`, after resolving the path, compute it relative to the root and reject it if any component equals `.git`, compared case-insensitively. Raise the existing edit error with a clear message.
2. Apply the same rejection in `_workspace_path`, so `read_file`, `write_file`, `list_dir` and the notebook tools refuse these paths too.
3. Add `.git` to the default sensitive patterns in `nsoh/utilities/sensitive.py`.
4. As a second layer, change `Sandbox._git` so every git invocation overrides the file-system-monitor setting to empty and points the hooks path at an empty location. A tampered config then cannot start a program.
5. Consider a third layer: create the sandbox with its git directory stored outside the working tree, so no workspace path can reach it.

Done when: edits and whole-file writes aimed at `.git/config` and at a file under `.git/hooks/` are refused in every permission mode, and a test that plants a monitor setting directly in the sandbox config shows that no command runs during the next diff or reset.

### 1.2 `/apply` reports success while changing nothing

- **Where:** `nsoh/patching/sandbox.py` (`apply_patch_to_repo`, about lines 253 to 299); `nsoh/patches.py` (`PatchStore.check`, `PatchStore.apply`); `nsoh/core/repl.py` (`cmd_apply`).
- **Evidence:** Reproduced.
- **Problem:** When the project folder is a subdirectory of a larger git repository, `git apply` treats the patch paths as outside the current directory and silently skips all of them. The pre-check, the apply and the reverse check all succeed. The REPL then rebuilds the sandbox, which drops the verified commits, and run patches are marked as applied.

Steps:

1. In `apply_patch_to_repo`, run every git invocation (pre-check, apply, reverse check, rollback) with the environment variable `GIT_CEILING_DIRECTORIES` set to the parent of the resolved destination directory. This stops git discovering the enclosing repository. The existing `run` helper already accepts extra environment variables.
2. Make the same change in `PatchStore.check`.
3. Add a content check. Before applying, record a hash of every file named in the patch headers, treating a missing file as absent. After applying, compare. If nothing changed, return failure with a message saying the patch touched no files.
4. Keep the reverse check as a secondary check, not as the proof of success.
5. Confirm that `cmd_apply` rebuilds the sandbox only after a successful return, and that a run's report is marked applied only after a successful return.

Done when: a test with a project nested inside another git repository shows the file content actually changed, and a test with a patch that touches nothing reports failure and leaves the sandbox commits intact.

### 1.3 The read-only command classifier can be bypassed

- **Where:** `nsoh/utilities/permissions.py` (`is_readonly`, `segments`, `SAFE`, `SAFE_GIT`, about lines 17 to 90).
- **Evidence:** Reproduced. Two of the bypasses were executed in plan mode and created and overwrote files.
- **Problem:** The classifier matches patterns against the raw command string. Commands that write files or run programs are classed as read-only and auto-approved in ask mode and allowed in plan mode. Over RPC and MCP there is no human approver, so this classifier is the only gate.

Known bypass shapes: a single ampersand that backgrounds a second command; redirects prefixed by an ampersand or a file-descriptor number; process substitution; bare `git stash`; `git branch` and `git tag` with a name; git's output-to-file option; git grep's open-in-pager option; `sed` with combined in-place flags or with its execute and write script commands; `uniq` with two file arguments; `tree` with an output file; ripgrep's preprocessor option; `sort`'s compress-program option.

Steps:

1. Replace the regex-based splitting with a tokenizer that returns shell operators as separate tokens and treats quoted text as literal. The standard library's shell lexer has a punctuation mode that does this.
2. Treat only pipe, and-then, or-else and semicolon as segment separators.
3. If any other operator token appears, classify the command as not read-only. This covers a single ampersand, every redirect form in either direction, and parentheses.
4. Keep refusing any command that contains a dollar sign, a backtick or a newline.
5. If tokenizing fails, for example on unbalanced quotes, classify the command as not read-only.
6. Remove `sed` from auto-approval entirely. Its script language cannot be made safe by checking flags.
7. Reduce the git subcommand list to a strict allow-list of read-only subcommands: status, diff, log, show, rev-parse, ls-files, blame, describe, shortlog, grep, ls-tree and cat-file. Remove stash, branch, tag, config and remote.
8. Add per-command forbidden options, matching both the separate-argument form and the attached-value form:
   - git: write output to a file, open files in a pager (long and short spellings), external diff.
   - ripgrep: preprocessor.
   - sort: output file, compress program.
   - tree: output file.
   - uniq: more than one positional argument.
9. Extend the parametrized classifier test in `tests/test_session_shell_ui.py` with every bypass shape above, plus a list of ordinary commands that must still pass, including quoted greater-than and ampersand characters inside grep patterns.

Done when: every bypass shape is classed as not read-only, the ordinary commands still pass, and the plan-mode test confirms none of the bypasses can run.

### 1.4 Deny rules and allow rules match the wrong commands

- **Where:** `nsoh/utilities/permissions.py` (`_spec_match`, about line 93; `decide`; `authorize`).
- **Evidence:** Reproduced.
- **Problem:** A rule matches only if every segment of the command starts with the rule's words. For deny rules this means a denied command passes when anything else is chained in front of it. For allow rules, the check ignores redirects, backgrounding and substitution, so allowing one program allows arbitrary commands that start with it.

Steps:

1. Split `_spec_match` into two behaviours: a deny rule matches if any segment matches; an allow rule matches only if all segments match.
2. For deny matching, compare the base name of the command, so a full path to the program still matches.
3. For deny matching, look through wrapper commands such as env, command, xargs, nohup and time to the real program.
4. For allow matching, reuse the tokenizer from 1.3. Refuse to match if the command contains a redirect, a background ampersand, a dollar sign or a backtick. The user can still approve such a command once.
5. In `authorize`, build the remembered rule from the same parsed tokens that the prompt displays, so the rule shown to the user and the rule stored are identical.

Done when: a deny rule for a program blocks it when chained after another command, when called by full path and when wrapped; and an allow rule for a program does not allow a command that redirects, backgrounds or substitutes.

### 1.5 The permission prompt and terminal output can be spoofed with control characters

- **Where:** `nsoh/core/ui.py` (`permission`, about lines 436 to 450; `ev_step`; `ev_output`; the streamed-thought path; `answer`); `nsoh/utilities/textio.py` (`SafeOut`).
- **Evidence:** Reproduced by the reviewer; the code path was read and confirmed.
- **Problem:** Model text, tool output and file content reach the terminal with control bytes intact. A command containing a carriage return and an erase-line sequence can display as a harmless command in the approval box. Clipboard-write and screen-clear sequences also pass through.

Steps:

1. Add one sanitising function that removes all control characters except newline and tab, including the escape character and the eight-bit control range.
2. Apply it to every piece of untrusted text before printing: model thoughts and answers, tool arguments, tool output, shell output lines and file content.
3. In the permission prompt, display the command in an escaped form so that any remaining unusual character is visible as an escape, not acted on by the terminal.
4. Leave the harness's own colour codes alone; sanitise first, then colour.

Done when: a test feeding a command with a carriage return and an erase sequence shows the full real command in the rendered prompt, and tests feeding clipboard, title and clear-screen sequences through step output and answers show them stripped.

### 1.6 Sensitive files are readable through the shell

- **Where:** `nsoh/utilities/permissions.py` (`SAFE`); `nsoh/utilities/isolation.py` (`wrap_command`); `nsoh/utilities/textio.py` (`child_env`).
- **Evidence:** Classifier result reproduced; the files themselves were not read.
- **Problem:** The sensitive-path exclusions apply only to the file tools. Reading a private key by absolute path, or printing the environment, is classed as read-only and auto-approved. The isolation wrapper mounts the whole file system readable.

Steps:

1. In the classifier, treat any argument that is an absolute path, starts with a tilde, or contains a parent-directory component as not read-only, so the command asks for approval.
2. Remove the environment-printing commands from the safe set.
3. In `child_env`, drop variables whose names contain key, token, secret or password before starting any child process.
4. In the Bubblewrap wrapper, cover each credential directory that exists in the home directory with an empty temporary file system. Start with the directories already named in `nsoh/utilities/sensitive.py`.

Done when: reading a file outside the sandbox asks for approval, the environment is not auto-printed, and a command run under the wrapper cannot list the user's SSH directory.

### 1.7 The hard-deny list blocks harmless commands and misses dangerous ones

- **Where:** `nsoh/utilities/permissions.py` (`HARD_DENY`, about lines 17 to 21; the sudo check in `decide`).
- **Evidence:** Reproduced.
- **Problem:** The patterns run against the raw string. Searching for the word shutdown, or echoing the word sudo, is refused in every mode. Meanwhile recursive deletion of the home directory with a trailing slash, with a glob, or with the root in quotes is not caught.

Steps:

1. Evaluate hard-deny rules per segment on parsed tokens, and look only at the command name, not at its arguments.
2. For the recursive-delete rule, normalise each target before comparing: remove quotes, expand a leading tilde and the home variable, and strip a trailing slash or trailing glob. Deny if the result is the root directory or the home directory.
3. Apply the same per-segment, command-name-only approach to the sudo check.
4. Add tests for both directions: the harmless commands must pass, the dangerous spellings must be denied.

Done when: both lists of test commands behave as described.

### 1.8 Applying a run patch destroys pending agent edits

- **Where:** `nsoh/core/repl.py` (`cmd_apply`, about lines 544 to 551); `nsoh/core/workspace.py` (`resync`).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** After any patch is applied, the sandbox is rebuilt and all its commits are dropped. If the applied patch was a run patch, the agent's own pending edits are lost, and the message says they are now in the destination.

Steps:

1. In `cmd_apply`, check whether the applied entry is a run patch and whether the workspace has agent commits.
2. If both are true, save the agent patch before rebuilding, rebuild the sandbox, then re-apply the saved patch through the normal verified-edit path.
3. If re-applying fails, write the saved patch to the runs directory, tell the user where it is, and do not claim it was applied.
4. Correct the message so it only says commits are represented in the destination when the agent patch was the one applied.

Done when: a test with one pending agent edit and one pending run patch shows the agent edit still pending after the run patch is applied.

### 1.9 Ctrl-C at the idle prompt quits and discards verified edits

- **Where:** `nsoh/core/repl.py` (main loop, about lines 170 to 193); `nsoh/core/ui.py` (the input helpers, about lines 448 and 462).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** An interrupt at the prompt is treated as end of input. Shutdown deletes the sandbox, and the agent's patch is saved nowhere. An interrupt at a question or permission prompt is swallowed, so the agent keeps running.

Steps:

1. Treat an interrupt at the idle prompt as "clear the current line", not as exit. Exit only on end of input or an explicit quit command.
2. On exit, if the workspace has unapplied commits, either ask the user to confirm, or write the patch to a new entry under the runs directory and print its location.
3. Treat an interrupt at a question or permission prompt as cancelling the whole agent turn.

Done when: tests show an interrupt at the prompt keeps the session alive, and exiting with pending commits leaves a recoverable patch on disk.

### 1.10 `nsoh apply-run` with a list number applies the wrong patch

- **Where:** `nsoh/cli.py` (`cmd_apply_run`, about lines 213 to 214).
- **Evidence:** Reproduced by the reviewer; code read and confirmed.
- **Problem:** The prefix match is tried before the list number. Every run id starts with the year, so a small number matches the newest run by prefix.

Steps:

1. Resolve the reference in this order: exact id, then list number, then prefix.
2. If a prefix matches more than one run, refuse and list the candidates.
3. Reuse the resolver the REPL already has, so both entry points behave the same.

Done when: a test with two runs shows that list number two selects the second run.

### 1.11 Files in a cloned repository's `.nsoh` directory are trusted

- **Where:** `nsoh/utilities/config.py` (`HarnessConfig.load`); `nsoh/rpc.py` (permissions path); `nsoh/core/repl.py` (permissions path).
- **Evidence:** From reading.
- **Problem:** A repository can ship its own `.nsoh/config.json` and `.nsoh/permissions.json`. The first can point the model URL at a remote server, which would receive source code. The second can pre-approve all shell commands.

Steps:

1. Move the persistent permission allow-list out of the repository into user-level configuration, keyed by the repository's resolved path.
2. When a config file sets a model URL that is not the local machine, ask the user to confirm before first use and remember the answer per repository.
3. Document that constitution contract scripts are executed, in the same place the README documents that tests are executed.

Done when: a repository that ships an allow-all permissions file gets no extra permissions, and a remote model URL triggers a confirmation.

---

## Part 2. Verification integrity

### 2.1 A no-op edit is verified and wins best-of-N

- **Where:** `nsoh/orchestrator/machine.py` (`_evaluate`, about line 214; `_verify`, about line 229; `_accept`, about line 243); `nsoh/core/workspace.py` (`try_edits`).
- **Evidence:** Reproduced.
- **Problem:** An edit whose replacement equals its search text produces no changes. Every verifier passes vacuously, tests are not run, and the attempt counts as passing. Selection prefers the fewest changed lines, so the no-op beats a real fix. The run reports a verified patch with an empty diff and exits zero.

Steps:

1. In `_evaluate`, treat an attempt with no changed files or an empty diff as failed, with a distinct failure kind such as no-op.
2. Do the same in `Workspace.try_edits` and `Workspace.adopt_changes`, so the agent path rejects no-op edits too.
3. In `_verify`, rank passing attempts first by verification strength (tests or contracts actually passed), then by size, then by model confidence.
4. At the end of a run, fail if the final patch is empty.

Done when: a test with one real fix and one no-op sample selects the real fix, and a run with only no-op samples fails.

### 2.2 Stop-on-first-failure plus the known-failures list hides regressions

- **Where:** `nsoh/verify/checks.py` (`TestVerifier._pytest`, about line 173; result handling, about lines 187 to 207).
- **Evidence:** Reproduced by the reviewer; code read and confirmed.
- **Problem:** Tests run with stop-on-first-failure. If a known failure runs first, the session stops, the only failed id is a known one, and the result is reported as passed. The tests that would catch the regression never run. Separately, known-failure ids are matched as glob patterns, so a parametrized id containing square brackets does not match itself. Also, the impacted file list is silently cut to six.

Steps:

1. Remove the stop-on-first-failure option from the verifier's pytest invocation.
2. Pass each known failure to pytest as a deselected test, so known failures do not run at all.
3. Match known-failure ids exactly by default. Allow glob matching only for entries explicitly marked as patterns in the constitution.
4. Either run all impacted test files or state in the verdict summary how many were skipped because of the cap.
5. Keep the "only known failures" pass path only if at least one other test passed.

Done when: a test with one known failure and one newly broken test reports failure, and a parametrized known-failure id recorded by the baseline command matches itself.

### 2.3 A run where every test is skipped counts as passed

- **Where:** `nsoh/verify/checks.py` (`TestVerifier.run`, about line 192); `nsoh/tools/builtin.py` (`run_tests`).
- **Evidence:** Reproduced.
- **Problem:** A zero exit code is treated as passed even when no test executed. This also counts as strong verification, which contradicts README design rule 6.

Steps:

1. After a zero exit code, parse pytest's summary line for the count of passed tests.
2. If no test passed, return a skipped verdict that is not counted as verification.
3. Apply the same rule in the `run_tests` tool so the agent's completion check is not satisfied by skipped tests.

Done when: a test where the only impacted test is skipped, and the patch breaks the code, does not produce a passed tests verdict.

### 2.4 Deletions, renames, emptied files and non-Python files are invisible to every verifier

- **Where:** `nsoh/verify/base.py` (`py_changed`, about lines 51 to 52); `nsoh/verify/checks.py` (scope check, about line 43; graph check; test selection); `nsoh/patching/sandbox.py` (`changed_files`, `changes`); `nsoh/zenith.py` (`gate`).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Deleted files are dropped from the list of changed Python files. The removed-symbol check is skipped when the new content is empty. Rename detection hides the deleted side. Files no verifier understands pass silently. The gate approved a patch deleting a module that other files import.

Steps:

1. In the sandbox diff commands, turn off rename detection so a rename appears as a deletion and an addition.
2. In the scope check, treat a deleted or emptied Python file as the removal of all its public symbols, subject to the existing removal allowance.
3. In test selection, include the importers of deleted or emptied modules among the touched symbols, so their tests run.
4. Add a rule to the pipeline: if a changed file was not examined by any verifier, add a blocking not-run verdict naming the file.
5. Stop filtering compiled-bytecode paths out of the changed list; reject them explicitly in the scope check.
6. Make the gate apply the same rules.

Done when: tests for deleting an imported module, emptying a file, renaming a module and adding an unexamined file each produce a blocking failure or a blocking not-run verdict.

### 2.5 The signature-break guard misses most real breaks

- **Where:** `nsoh/verify/checks.py` (`_breaking`, about lines 125 to 139; `GraphVerifier.run`, about lines 146 to 166).
- **Evidence:** Reproduced.
- **Problem:** When the new signature has variadic parameters, the function returns no problem on both branches of its condition. A removed default and a parameter inserted before existing ones are not detected. Classes are skipped, so constructor changes are never checked. Callers in the same file or in any other changed file are excluded. A removed public method passes.

Steps:

1. Rewrite `_breaking` to compare how the old call shapes bind to the new signature: every previously valid positional count and every previously valid keyword must still bind.
2. Remove the early return for variadic signatures; handle variadics inside the binding comparison.
3. Detect a removed default and a newly required parameter in any position.
4. Stop skipping classes. Compare the constructor of the old and new class and map callers of the class to it.
5. Include callers in the same file and in other changed files, checking them against the new source.
6. Treat a removed public method as a removed public symbol in the scope check.

Done when: tests cover each case above and each reports a break when a caller is not updated.

### 2.6 The model can widen its own edit scope and rewrite tests

- **Where:** `nsoh/orchestrator/machine.py` (`_resolve_needs`, about lines 145 to 156); `nsoh/verify/checks.py` (scope check, about line 38).
- **Evidence:** Reproduced by the reviewer; code read and confirmed.
- **Problem:** Any indexed file the model names as needed is added to the set of files it may edit. New files under the tests directory are always allowed. A scripted model asked for the test file, rewrote the failing assertion and received a verified result.

Steps:

1. Change `_resolve_needs` so a requested file is added to the context only, never to the editable set.
2. In the scope check, flag any modification of an existing test file. Require an explicit allowance in the task or constitution before accepting it.
3. Exclude pytest configuration files, such as the shared fixtures file, from the new-test-file exemption.
4. Record in the report when a patch changes tests, so a reader can see it.

Done when: the reviewer's scenario ends in a scope failure, and a legitimate new test file is still accepted.

### 2.7 The weak-verification label is nearly invisible

- **Where:** `nsoh/orchestrator/machine.py` (`_accept`, about line 243); `nsoh/orchestrator/report.py` (about line 36); `nsoh/zenith.py` (`gate`, `submit`); `nsoh/cli.py` (`cmd_run`).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Weakness is computed from which checks ran, not which passed, so a failed advisory contract hides it. The label lives only in a history string. The report headline always says verified patch, the JSON report has no flag, and the exit code is zero.

Steps:

1. Compute strength from verdict status: strong only if a tests or contracts verdict has passed status.
2. Add a strength field to the run report, the JSON report, the gate result and the submit result.
3. Change the report headline to say accepted with weak verification when strength is weak.
4. Give weak acceptance its own non-zero exit code, and document it.

Done when: a run with no passing tests or contracts shows the weak label in the headline, the JSON and the exit code.

### 2.8 Environment failures are treated as bad patches and remembered forever

- **Where:** `nsoh/orchestrator/router.py` (about lines 40 to 48); `nsoh/memory/episodic.py` (about lines 34 to 36); `nsoh/orchestrator/machine.py` (seed and duplicate handling, about lines 167 and 182).
- **Evidence:** Reproduced by the reviewer. The contract exit-77 path is from reading.
- **Problem:** The router sees only the name of the failing verifier, not its status. A missing pytest, a timeout or a skipped mandatory contract is routed to repair as if the patch were wrong. Each attempt is stored as a failed episode keyed only on the edit and the goal. Sampling seeds are deterministic, so re-running the goal after fixing the environment replays the same samples and rejects all of them as duplicates.

Steps:

1. Add the verdict status to the router's signals.
2. Route not-run and error statuses straight to escalation with an environment reason. Do not spend repair rounds on them.
3. In episodic memory, store an attempt as a dead end only when a verifier reported a real failure.
4. Include a hash of the base file content in the episode key, so a changed file invalidates old episodes.
5. Add the run id to the sampling seed, so a re-run does not replay identical samples.
6. Consider an expiry for stored episodes.

Done when: the reviewer's scenario (fail once because of the environment, fix it, re-run) evaluates fresh attempts on the second run.

### 2.9 Edits to git-ignored paths are invisible and survive reset

- **Where:** `nsoh/patching/sandbox.py` (`stage`, `reset`, `changed_files`, about lines 103 to 118).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** The sandbox copies the repository's ignore file. Changes to ignored paths are not staged, so no verifier sees them, and reset does not remove them. They persist into later attempts.

Steps:

1. When staging in the sandbox, force-add ignored files so they appear in the diff.
2. When resetting, also remove ignored files.
3. Decide whether edits to ignored paths should be allowed at all; if not, reject them in the scope check with a clear message.

Done when: an edit to an ignored file appears in the changes, and is gone after reset.

### 2.10 A malformed constitution or config file silently loads as empty

- **Where:** `nsoh/memory/constitution.py` (`load`, about lines 30 to 35); `nsoh/utilities/config.py` (`load`, about lines 48 to 50); `nsoh/utilities/textio.py` (`read_json`).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** A syntax error in the constitution, such as a trailing comma, makes protected paths, contracts and known failures all disappear with no warning.

Steps:

1. In both loaders, distinguish a missing file from a file that exists but does not parse.
2. When the file exists but does not parse, stop with an error naming the file and the parse position.
3. Validate field types after loading. In particular, reject a string where a list is expected.
4. Apply the same rule to the fact ledger, which currently empties itself on a type error and is then overwritten.

Done when: a constitution with a trailing comma stops the command with a clear error.

---

## Part 3. Sandbox and shell runtime

### 3.1 The Bubblewrap wrapper breaks the shell tool

- **Where:** `nsoh/utilities/isolation.py` (`wrap_command`, about lines 54 to 85; `capability`); `nsoh/utilities/shell.py` (`run_shell`, about line 104); `nsoh/tools/builtin.py` (`shell`).
- **Evidence:** Reproduced. The macOS and Firejail notes are from reading.
- **Problem:** The device and proc mounts are listed before the read-only bind of the root, so the root bind covers them and the null device becomes unusable. Pytest crashes at startup. The temporary directory is read-only, so temporary files land inside the sandbox tree. The login-shell flag runs profile scripts on every command. The wrapper is applied to repository-mode commands too, which therefore have no network. The tests disable the wrapper, so none of this is caught.

Steps:

1. Reorder the Bubblewrap arguments: read-only bind of the root first, then the device mount, then the proc mount, then an empty temporary file system on the temp directory, then the writable bind of the working directory, then the change-directory option.
2. Replace the login-shell flag with the plain command flag.
3. Add a mode parameter to `run_shell` and pass it through to `wrap_command`. Have the `shell` tool pass the value of its `where` argument.
4. For repository mode, either skip the wrapper or keep it and share the network. Pick one and document it.
5. In `capability`, run a trivial command through Bubblewrap once and cache the result. If it fails, report policy-only mode.
6. Review the macOS profile for the same two problems: writing to the null device and to the temp directory is denied by the blanket write rule.
7. Review the Firejail arguments: the private-home option replaces the home directory, which hides virtual environments stored there.
8. Add an integration test that runs a real pytest invocation through `run_shell` with the wrapper active. Skip it when Bubblewrap is not installed.
9. Install Bubblewrap in one CI job so that test actually runs.
10. Update the README paragraphs that describe the sandbox shell as not isolated.

Done when: the integration test passes with Bubblewrap installed, a command that writes to the null device succeeds, and no temporary directories are left in the sandbox tree.

### 3.2 The output cap does not cap memory

- **Where:** `nsoh/utilities/shell.py` (read loop, about line 178).
- **Evidence:** Reproduced. A 300 MB line with no newline raised the process from 16 MB to 875 MB with a 4 MB cap.
- **Problem:** The loop reads whole lines, so a single line is held in memory regardless of the cap. After the cap is passed, the loop keeps reading and discarding until the timeout.

Steps:

1. Read with a bounded line length, so no single read exceeds a fixed size such as 64 KB.
2. Once the total passes the cap, kill the process group and stop reading.
3. Report in the result that the command was stopped for exceeding the output cap.

Done when: the same 300 MB test leaves memory near its starting level and returns promptly.

### 3.3 Sandboxes leak

- **Where:** `nsoh/cli.py` (`cmd_mcp`, about line 259); `nsoh/mcp_server.py` (`serve`); `nsoh/core/workspace.py` (constructor, `close`).
- **Evidence:** Reproduced.
- **Problem:** The MCP server never closes its workspace, so every session leaves a full copy of the repository under the sandboxes directory. Nothing removes sandboxes left by a crash.

Steps:

1. Wrap the MCP serve loop so the workspace is always closed on exit, as the RPC server already does.
2. When a sandbox is created, write a small owner file next to it containing the process id.
3. When any workspace starts, remove sandboxes whose owner process no longer exists, and remove their owner files.
4. Add a `nsoh clean` command that does the same sweep on demand.
5. Also close the workspace's index and evidence store on the same path.

Done when: running and ending an MCP session leaves no sandbox, and a sandbox left by a killed process is removed on the next start.

### 3.4 The RPC apply method never refreshes the sandbox

- **Where:** `nsoh/rpc.py` (`dispatch`, the apply and patch-apply branches, about lines 79 to 94).
- **Evidence:** From reading.
- **Problem:** After applying, the sandbox still holds the applied commits. A later apply sends the cumulative patch and fails.

Steps:

1. Route the plain apply method through the patch store's check and apply, like the patch-apply method.
2. After a successful apply, rebuild the sandbox, as the REPL does.
3. Return the applied state in the result so the extension can update its view.

Done when: two edits applied one after the other over RPC both succeed.

### 3.5 Git error output can end up inside patch text

- **Where:** `nsoh/utilities/util.py` (`run`, about line 51); callers that request exact output, such as `patch_since_base`.
- **Evidence:** From reading.
- **Problem:** The helper appends the error stream to the output stream. Any git warning would be appended to the patch.

Steps:

1. When exact output is requested, return only the output stream.
2. Make the error stream available separately for the callers that need it.
3. Check each caller that requests exact output and confirm it does not rely on the combined text.

Done when: a test that forces a git warning shows the patch text unchanged.

### 3.6 The RPC and MCP servers crash on a line that is not a JSON object

- **Where:** `nsoh/rpc.py` (`serve`); `nsoh/mcp_server.py` (`serve`, `handle`).
- **Evidence:** From reading.
- **Problem:** Both loops call dictionary methods on whatever the line decodes to. An array, a number or null raises an uncaught error.

Steps:

1. After decoding, check that the value is an object.
2. If it is not, reply with an invalid-request error and continue the loop.
3. Make the same check in the extension's reader for lines that decode to null.

Done when: sending an array, a number and null to each server gets an error reply and the server keeps running.

---

## Part 4. Crashes and a stuck agent

### 4.1 One line of source crashes every graph command

- **Where:** `nsoh/index/graph.py` (`deref`, about lines 109 to 119; `_method_in_mro`; `_resolve`, about lines 170 to 176).
- **Evidence:** Reproduced.
- **Problem:** A module-level name assigned from an attribute of itself, or two names assigned from each other, sends the alias resolver into unbounded recursion. Building the graph then fails for the whole repository.

Steps:

1. Pass a set of already-visited symbol ids through `deref`, `_resolve` and `_method_in_mro`.
2. Return the current id unchanged when it is already in the set.
3. Skip alias symbols that refer to themselves at index time.
4. Wrap graph construction per file, so an unexpected error in one file is recorded as a warning and does not stop the build.

Done when: a repository containing the self-referential alias builds its graph and reports the alias as unresolved.

### 4.2 One pathological file stops indexing or workspace creation

- **Where:** `nsoh/index/symbols.py` (`index_source`, about lines 128 to 131); `nsoh/index/store.py` (`update`, about lines 97 and 119); `nsoh/adapters/notebook.py` (`parse_notebook`, about lines 24 to 38).
- **Evidence:** Reproduced by the reviewers for a deeply nested expression, a notebook with a non-string cell type and a deeply nested notebook. The null-byte case on Python 3.10 and 3.11 is from reading.
- **Problem:** Only syntax errors are caught while parsing Python, and only a narrow set of errors while parsing notebooks. Any other error aborts the whole index update.

Steps:

1. In `index_source`, also catch value errors, recursion errors and memory errors, and record them as the file's index error.
2. In the notebook parser, check that each cell type is a string before using it.
3. In `Index.update`, isolate each file: on any unexpected error, record it against that file and continue.
4. Add a schema version to the index database and rebuild the cache when it does not match.

Done when: a repository containing each bad file still indexes, and each bad file is listed with its error.

### 4.3 Plain questions can never finish

- **Where:** `nsoh/core/apcm.py` (task classification patterns, about lines 375 to 381; `finish_gate`, about lines 558 to 571); `nsoh/core/agent.py` (about lines 534 to 540).
- **Evidence:** Reproduced by the reviewer; the patterns were read and confirmed.
- **Problem:** Any task containing words such as why, bug, error, move or extract is classed as a debugging or refactoring task. The final answer is then refused until an edit is committed and a verifier passes. A correct answer to a question is rejected until the step limit.

Steps:

1. Require a committed change only when the task is phrased as an instruction to change something, or when a write has already happened in this turn.
2. Classify tasks that are phrased as questions as read-only, even if they contain debugging words.
3. Count consecutive finish-gate rejections. After two, accept the answer and mark it as not verified.
4. Add the reviewer's example phrasings as classification tests.

Done when: each example question finishes with an answer in a normal number of steps.

### 4.4 A symbol read that needed name correction never counts as a read

- **Where:** `nsoh/core/apcm.py` (`Sufficiency.note`, about lines 452 to 455); `nsoh/tools/builtin.py` (`_noted`, about lines 60 to 65); `nsoh/core/agent.py` (about lines 585 to 606).
- **Evidence:** Reproduced by the reviewer; code read and confirmed.
- **Problem:** The gate looks for the file header at the very start of the tool output. When the resolver corrected the name, a note is placed before the header, so the file is never marked as read. The edit is blocked, the re-read is served from cache, and the loop guard never fires.

Steps:

1. Stop parsing the read file out of the output text. Have the read tools return the file path in their structured result, and mark the file as read from that.
2. Count gate-blocked calls toward the loop limit.
3. Do not serve a cached result without also updating the gate's record of what was read.

Done when: reading a symbol by a bare homonym or a dotted path, then editing its file, succeeds.

### 4.5 The model sees at most 1,400 characters of any tool result

- **Where:** `nsoh/core/agent.py` (`_view`, about lines 248 to 255; the fitting levels, about line 337); `nsoh/tools/builtin.py` (`recall_step`, about lines 572 to 597).
- **Evidence:** Reproduced by the reviewer; code read and confirmed.
- **Problem:** The view limit is a constant unrelated to the context window. The recovery tool's own output is clipped by the same limit, so the rest of a long result cannot be read. The file still counts as read for the edit gate.

Steps:

1. Derive the view limit from the budget left after the fixed sections, with the current value as a floor.
2. Make the recovery tool's page size no larger than the current view limit, and exempt its output from further clipping.
3. Honour the page argument for every body length.
4. Make the truncation marker name a call that actually returns the next part.
5. Record which line ranges were actually shown, for use by item 4.8.

Done when: a test reading a 240-line file can reach every line through the recovery tool.

### 4.6 Completion receipts are both too strict and too loose

- **Where:** `nsoh/core/apcm.py` (about lines 413 to 418, 440 to 445 and 469 to 474).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** In a repository with no tests, or with one failing test, an edit can never be finished. A change made through the shell tool does not count as a change even though the workspace verified and committed it. Any unrelated passing test satisfies the verification requirement.

Steps:

1. Accept the edit's own tests verdict, when it passed, as verification.
2. Accept any workspace commit as the change receipt, whichever tool produced it.
3. Require the passing test run to include at least one test impacted by the changed files, when such tests exist.
4. When no tests exist, allow finishing and mark the result as weakly verified.
5. Take receipts from structured results, not from wording in the output text.

Done when: the reviewer's three scenarios behave correctly: a documentation fix finishes, a shell-made change counts, and an unrelated test does not unlock completion.

### 4.7 Argument alias correction never runs by default

- **Where:** `nsoh/core/agent.py` (about lines 486 to 491 and 554); `nsoh/llm/client.py` (about lines 32 to 35).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Strict schema validation rejects a call with an aliased argument name before the alias normaliser sees it. The rejection message has no detail and counts toward the invalid-reply limit.

Steps:

1. Run alias normalisation before validation.
2. When validation fails, report the errors of the schema variant whose tool name matched, not a generic message.
3. Do not count a reply that was repaired by normalisation as invalid.

Done when: a call using a known alias succeeds with strict schema on.

### 4.8 The loop guard and the read-before-edit gate have gaps

- **Where:** `nsoh/core/agent.py` (about lines 399 to 402, 425, 560 to 583 and 595 to 598); `nsoh/core/apcm.py` (about lines 434 to 437 and 456 to 459); `nsoh/core/repl.py` (about line 226).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Failing mutating calls advance the state counter, so identical failures are never seen as repeats. Cached results are replayed for repository-mode commands after the files changed. Stripping a leading dot-slash also strips the dot from dot-directories, so those files skip the gate. Files merely mentioned in attachments count as read even when they were dropped from the prompt. A one-line read counts as reading the whole file.

Steps:

1. Advance the state counter only when a call actually changed something.
2. Exclude repository-mode shell commands, the ask-user tool and other non-deterministic tools from cache replay.
3. Replace the character-stripping call with one that removes only an exact leading dot-slash prefix.
4. Mark attached files as read only after prompt fitting, and only for what was actually included.
5. Track the line ranges shown for each file. Require the edit location to overlap a shown range.
6. Tell the user when an attachment was dropped, not that it was attached.

Done when: tests cover each gap: repeated identical failures stop the run, a changed repository file is re-read, a dot-directory file needs a read, a dropped attachment does not unlock edits, and an unread region cannot be edited.

### 4.9 Tool output can forge harness sections in the prompt

- **Where:** `nsoh/core/agent.py` (prompt assembly, about lines 267 to 269, 345 and 370); `nsoh/core/toolbook.py` (about lines 203 to 207 and 259 to 260).
- **Evidence:** Reproduced by the reviewer for the prompt. The toolbook persistence is from reading.
- **Problem:** Sections are plain header lines. A file whose content contains the same header text appears in the prompt as a real section. The first line of failing tool output is also saved to the toolbook and replayed in later sessions as instructions.

Steps:

1. Wrap each tool result in a delimiter that includes a random token generated per run, and tell the model in the system prompt that only text outside those delimiters is from the harness.
2. Alternatively or additionally, prefix every line of tool output so no line can start with a header marker.
3. Before saving anything to the toolbook, strip header markers and limit it to a short plain-text error signature.
4. Label replayed toolbook content as observations, not as instructions.

Done when: the reviewer's forged-header docstring appears inside a tool block and not as a top-level section.

### 4.10 Small context windows cannot run, and budgets ignore the model's real window

- **Where:** `nsoh/core/prompting.py` (about lines 158 and 166); `nsoh/core/models.py` (about lines 89 to 90); `nsoh/utilities/telemetry.py` (about lines 64 to 68).
- **Evidence:** Small-window failure reproduced by the reviewer. The rest is from reading.
- **Problem:** The full system prompt needs about 4,700 estimated tokens. With the default generation reserve, any window under about 7,700 fails before the first step, so the slim-prompt branch can never run. When the configured window exceeds the model's maximum, only a warning is printed. Estimated and real token counts are never compared.

Steps:

1. Choose the slim prompt from the budget actually available after the reserve, not from a fixed threshold.
2. Clamp the planning window to the smallest of the configured value, the model's maximum and the loaded context length.
3. After each request, compare the server-reported prompt token count with the estimate and adjust the estimate ratio.
4. Warn when the reported count is close to the window.
5. Add a test that runs one step at a window of 6,000.

Done when: the 6,000 window test completes a step.

### 4.11 A malformed integer argument crashes the tool registry

- **Where:** `nsoh/tools/registry.py` (`_coerce`, about lines 96 to 97).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** The digit check accepts strings such as a doubled minus sign or a superscript digit, which the integer conversion then rejects. The error escapes the registry's protective handler.

Steps:

1. Guard the integer conversion so a failure returns the original value.
2. Let the existing type check then report a normal bad-argument result.

Done when: both example strings produce a bad-argument result, not an exception.

---

## Part 5. Index, retrieval and model client

### 5.1 Source-root layouts and dotted imports resolve nothing

- **Where:** `nsoh/index/graph.py` (about lines 21 to 25, 46, 60 to 75 and 161 to 169); `nsoh/verify/checks.py` (test environment, about line 174).
- **Evidence:** Reproduced by the reviewer. The editable-install consequence is from reading.
- **Problem:** Module names are computed relative to the repository root only. A package under a source directory has no resolvable absolute imports. An import of a dotted module followed by a fully qualified call is not resolved either. The result is no callers and no impacted tests, so every patch is weakly verified at best.

Steps:

1. Detect source roots from the packaging configuration, from a conventional source directory, or by matching module names against file path suffixes.
2. Compute module names relative to the detected source root.
3. For an import of a dotted module, bind the first component and resolve the rest as an attribute chain.
4. Put the detected source roots on the module search path when running tests and contracts.

Done when: the reviewer's source-layout repository reports the same callers and impacted tests as the flat layout.

### 5.2 Symbol lookup matches by raw suffix

- **Where:** `nsoh/index/store.py` (`find`, about lines 219 to 225).
- **Evidence:** Reproduced by the reviewer; code read and confirmed.
- **Problem:** A query matches any symbol id that ends with it. A partial word finds unrelated symbols, and an empty query matches everything. This breaks the claim that hallucinated names are dropped.

Steps:

1. Require the suffix match to begin at a name boundary: a dot, the file separator or a path separator.
2. Reject empty queries and queries shorter than three characters.
3. Check each caller of `find` for reliance on the loose behaviour.

Done when: a partial word no longer matches a longer unrelated name, and an empty query returns nothing.

### 5.3 The stop-word list swallows whole goals

- **Where:** `nsoh/retrieval/hybrid.py` (about lines 13 to 22 and 77 to 85); `nsoh/orchestrator/machine.py` (about lines 125 to 127).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** The list contains common task words such as fix, update, add, method and class. A goal made only of such words produces no search tokens, and the task escalates before any model call. The test filter is also applied after the result cut, and matches any text containing the letters of the word test.

Steps:

1. When filtering leaves no tokens, search with the unfiltered tokens.
2. Apply the test filter before truncating the result list.
3. Match the word test on word boundaries or on the indexed test flag.

Done when: the reviewer's example goals each return candidates.

### 5.4 One oversized function escalates immediately

- **Where:** `nsoh/orchestrator/machine.py` (about lines 141 to 142 and 288 to 292); `nsoh/orchestrator/decompose.py` (about lines 58 to 60); `nsoh/retrieval/packer.py`.
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Any context overflow goes to decomposition. A single function cannot be split, so the task escalates with no model call. The relevance-windowed pack is built and never shown. The manifest also names a tool that does not exist in the batch pipeline.

Steps:

1. When the split returns nothing, continue to the propose phase with the windowed pack.
2. Remove references to agent-only tools from the batch manifest, or provide an equivalent request mechanism.
3. Apply the same rule to child subtasks.

Done when: the reviewer's 400-line function scenario reaches the model.

### 5.5 Budgets ignore the context window, and replies are capped at 2,048 tokens

- **Where:** `nsoh/utilities/config.py` (about lines 15 to 17); `nsoh/retrieval/packer.py`; `nsoh/llm/client.py` (`chat`, about line 153); `nsoh/core/agent.py` (about line 478); `nsoh/orchestrator/machine.py` (about line 168).
- **Evidence:** Budget overflow reproduced by the reviewer. The reply cap was confirmed by reading; its effect on large edits is from reading.
- **Problem:** The pack and map budgets are never limited by the window, so a small window is silently overfilled and truncated by the server. Neither the agent nor the batch pipeline passes a reply limit, so the default applies and the generation reserve setting is ignored. A reply cut for length is reported as a parse failure and retried identically.

Steps:

1. Compute the pack budget as the smaller of the configured value and the window minus the generation reserve and fixed overhead.
2. Scale the map budget with it.
3. Drop whole blocks when over budget; do not cut inside a code block.
4. Pass the generation reserve as the reply limit in every model call.
5. When the server reports the reply stopped for length, return a distinct truncated result.
6. On a truncated result, tell the model to split the write into smaller edits, and do not retry the same request unchanged.

Done when: a run with a window of 8,192 produces a pack within the window, and a deliberately long reply is reported as truncated.

### 5.6 Entry points in `pyproject.toml` are never recognised

- **Where:** `nsoh/index/graph.py` (about line 273).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** The pattern cannot match quoted values, so console scripts are not entry points. Command-line code is labelled unreachable.

Steps:

1. Parse the file with the standard TOML parser where available.
2. Keep a pattern fallback for Python 3.10 that accepts optional quotes.
3. Read both the scripts table and the entry-points tables.

Done when: a quoted console script makes its target production-reachable.

### 5.7 The reasoning graph merges opposites and forgets refutations

- **Where:** `nsoh/reasoning/got.py` (about lines 62 to 64, 121 to 130, 138 to 143 and 164 to 175).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Near-duplicate merging has no negation handling, so a hypothesis and its negation merge. Eviction removes refuted nodes first, erasing the record of what not to revisit. The model can mark any node supported or refuted with no evidence. Once the open-node limit is reached, every addition is rejected.

Steps:

1. Do not merge two nodes when one contains a negation word the other lacks.
2. Change eviction to remove the oldest evidence and completed nodes first, and keep a short stub for each refuted hypothesis.
3. Never evict the node currently receiving evidence or the parent of a node being added.
4. Restrict the status operation to done and blocked. Derive supported and refuted only from attached evidence.
5. When the limit is reached with no safe candidate, raise the limit or summarise, and do not reject the addition.

Done when: the reviewer's four scenarios pass.

### 5.8 Ollama errors are mishandled

- **Where:** `nsoh/llm/client.py` (about lines 126 to 131, 139 to 145 and 165 to 169); `nsoh/core/agent.py` (about lines 446 to 453 and 494 to 502); `nsoh/core/models.py` (about lines 61 to 66).
- **Evidence:** Reproduced by the reviewers with a fake server. The keep-alive point is from reading.
- **Problem:** An incomplete response raises an uncaught error and aborts the run. HTTP error bodies are discarded, so a model-not-found reply becomes a schema downgrade and then a server-unreachable message. An error line in a stream is reported as a stream that ended early. Only the warm-up call asks the server to keep the model loaded.

Steps:

1. Catch the HTTP library's protocol errors on the non-streaming path and return a transport failure.
2. Read the body of HTTP error responses and include the server's message in the result.
3. Downgrade to the loose schema only on a bad-request reply whose message mentions the format or grammar.
4. Surface an error line found in a stream as the failure message.
5. Give transport failures their own kind, stop after two in a row, and do not count them as parse failures.
6. Send the keep-alive setting with every chat request.
7. Check the default window in the model load helper; it looks like a typo.

Done when: the fake-server tests show the real server message for a missing model, and a cut response does not abort the run.

---

## Part 6. REPL and CLI

### 6.1 `/set` cannot turn a boolean off and several keys do not take effect

- **Where:** `nsoh/core/repl.py` (`cmd_set`, about lines 642 to 650); `nsoh/core/agent.py` (about lines 229 to 232).
- **Evidence:** Reproduced by the reviewer; code read and confirmed.
- **Problem:** The value is converted by calling the current value's type on the text, and any non-empty text converts to true. Several settings are captured when the agent is built and are not refreshed. Changing the model updates the config but not the client. Tuple and path settings report success and do nothing.

Steps:

1. Parse boolean settings from an explicit list of accepted true and false words. Reject anything else.
2. Reject keys of unsupported types with a message, not a success line.
3. After any change, discard the cached agent so it is rebuilt.
4. Propagate model and server URL changes to the client and the model manager.
5. Validate numeric ranges for window and budget settings.

Done when: turning each boolean off shows it off, and a changed model is used by the next request.

### 6.2 Any apostrophe breaks a slash command

- **Where:** `nsoh/core/repl.py` (`slash`, about line 266).
- **Evidence:** Reproduced by the reviewer; code read and confirmed.
- **Problem:** Every command line is split with shell quoting rules, even though most commands use the raw remainder. An unpaired apostrophe raises an error.

Steps:

1. Take the command name by splitting on the first run of whitespace only.
2. Use shell-style splitting only inside the commands that need separate arguments.
3. In those commands, fall back to plain whitespace splitting when quoting is unbalanced.

Done when: remembering a note, searching and running a goal that each contain an apostrophe all work.

### 6.3 Failures print nothing or exit with success

- **Where:** `nsoh/core/repl.py` (about lines 483 to 488 and 609 to 611); `nsoh/core/models.py` (about lines 20 to 24 and 48 to 59); `nsoh/cli.py` (about lines 266 to 271).
- **Evidence:** Reproduced by the reviewer for the REPL commands. The CLI exit codes are from reading.
- **Problem:** Chatting against a dead server prints only a header. Listing models prints an empty line. The model commands exit zero when the server is down or a pull fails.

Steps:

1. Check the result of each model call and print the error when it failed.
2. Distinguish a server that cannot be reached from a server with no models.
3. Exit non-zero from the model commands on any failure.
4. Show the error text from a pull stream.

Done when: each command against a stopped server prints a clear message, and the CLI commands exit non-zero.

---

## Part 7. State across sessions

### 7.1 `nsoh learn` double-counts sessions already recorded live

- **Where:** `nsoh/core/learn.py` (about lines 39 to 55); `nsoh/core/toolbook.py` (about lines 212 to 225); `nsoh/core/agent.py` (about lines 435 to 440 and 607).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Live recording does not add the session to the ingested set, so a later learn pass counts every call and recipe again.

Steps:

1. When the agent records a step live, add the session id to the ingested set, or store a per-session high-water mark of recorded steps.
2. In the learn pass, skip steps at or below the mark.
3. Apply the same rule to recipe distillation.

Done when: running the learn pass after a live turn leaves all counts unchanged.

### 7.2 A saved name correction hides a real symbol added later

- **Where:** `nsoh/core/symbolbook.py` (about lines 87, 117 to 119 and 144 to 149).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Saved corrections are consulted before the index. If a fuzzy correction was saved for a name and a symbol with that exact name is created later, the saved correction still wins.

Steps:

1. Look up exact ids, qualified names and bare names in the index before consulting saved corrections.
2. When loading saved corrections, drop any whose key now equals a real symbol name.
3. Keep pruning entries whose target no longer exists.

Done when: the reviewer's scenario resolves to the new symbol.

### 7.3 A resumed session tells the model that discarded edits exist

- **Where:** `nsoh/core/session.py` (about lines 217 to 222); `nsoh/core/repl.py` (about lines 190 to 193).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** The session digest lists edits from earlier turns. On resume, the sandbox is rebuilt from the repository, so unapplied edits are gone, but the digest still presents them as done.

Steps:

1. Record for each turn whether its edits were applied to the repository.
2. When loading a session, mark unapplied edits in the digest as lost.
3. Better, combine with item 1.9: save the agent patch on exit and offer to re-apply it on resume.

Done when: a resumed session's digest does not claim an edit that is not in the repository or the sandbox.

### 7.4 Session files are rewritten every step and ids can collide

- **Where:** `nsoh/core/session.py` (about lines 44 to 54, 132 to 137 and 252 to 257); `nsoh/core/repl.py` (about line 184).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** The whole session is rewritten on every step, so cost grows with the square of the step count. Outputs are also duplicated in the evidence store. Two sessions created in the same second get the same id and file. Every REPL exit saves an empty session.

Steps:

1. Store steps in an append-only log, one record per step, and keep the session header separate.
2. Store a reference to the evidence store for large outputs, not a second copy.
3. Create the session file at creation time with exclusive creation, and add a random suffix to the id.
4. Do not save a session that has no turns.
5. Add a retention rule for the evidence store.

Done when: 300 long steps save in roughly constant time each, and two sessions created together get different files.

### 7.5 Shared state files are last-writer-wins across processes

- **Where:** `nsoh/utilities/textio.py` (`write_json`, about line 322); `nsoh/core/workspace.py` (the shared database and book paths); `nsoh/index/store.py`.
- **Evidence:** From reading.
- **Problem:** Atomic writes use a fixed temporary name, so two writers can collide. Each process rewrites whole files from its in-memory copy. One index database is shared between the repository view and every sandbox view.

Steps:

1. Use a unique temporary name for each write, created in the same directory.
2. Take a lock file for the read-modify-write of each shared book, and re-read before writing.
3. Give each workspace its own index database, or key the shared one by root path.
4. Close database connections that are currently left open: the episodic store, the summariser and the searcher.

Done when: a test with two concurrent writers loses no update.

---

## Part 8. Editing and encoding

### 8.1 Carriage returns in edit text corrupt line endings

- **Where:** `nsoh/patching/edits.py` (about lines 117 to 131).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** File text is normalised to line feeds but the edit's search and replacement text are not. An edit carrying CRLF produces a doubled carriage return in a CRLF file and mixed endings in a line-feed file.

Steps:

1. Normalise newlines in both the search and the replacement text when the edit is received.
2. Let the existing write path restore the file's own line-ending style.

Done when: the reviewer's two cases leave the files with their original, consistent endings.

### 8.2 Files with mixed line endings are flattened

- **Where:** `nsoh/utilities/textio.py` (about lines 194 to 203, 215 to 219 and 237).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** On any write, a file with mixed endings is rewritten in its majority style, and a lone carriage return becomes a line break. This contradicts the byte-compatibility claim.

Steps:

1. Choose a policy: preserve each line's own terminator, or refuse to edit mixed files.
2. For preservation, keep the terminator of every line when reading and reuse it when writing; use the majority style only for new lines.
3. For refusal, return a clear message naming the file and the counts of each style.
4. Update the README claim to match the chosen policy.

Done when: a one-character edit to a mixed file changes only that character, or is refused with the message.

### 8.3 Rollback does not restore the original bytes

- **Where:** `nsoh/patching/edits.py` (about lines 160 to 173).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** When a multi-file edit fails part-way, rollback rewrites files from decoded, normalised text. An interrupt skips rollback entirely.

Steps:

1. Roll back by writing the saved original bytes.
2. Run rollback for every kind of interruption, including a keyboard interrupt, then re-raise.
3. Restore the original file mode as well.

Done when: after a forced failure on the second file, the first file is byte-identical to its original.

### 8.4 Whitespace-tolerant matching ignores block structure

- **Where:** `nsoh/patching/edits.py` (about lines 38 to 41 and 123 to 131).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Lines are compared with all leading whitespace removed, so a search can match code whose indentation differs in a meaningful way, and the replacement silently moves a line out of its block. Re-indentation uses spaces only, so tab-indented files such as makefiles are damaged. A fuzzy deletion leaves a blank line.

Steps:

1. Compare indentation relative to the first matched line, so the shape of the block must agree.
2. Re-indent the replacement with the file's own indent characters.
3. When the replacement is empty, remove the matched lines completely.
4. Report in the tool result when a fuzzy match was used.

Done when: the reviewer's three cases are each either applied correctly or refused.

### 8.5 New files get owner-only permissions and symlinks are replaced

- **Where:** `nsoh/utilities/textio.py` (about lines 253 to 267); `update_nsoh.py` (about lines 2810 to 2823).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Atomic writes create new files through a temporary file, which is owner-only. A write to a symlink replaces the link with a regular file.

Steps:

1. After creating a new file, set its mode from the process's default mask.
2. Before replacing, resolve a symlink and write to its target.

Done when: a new file has normal permissions and a symlink is still a symlink after a write.

### 8.6 Changing a file's encoding leaves its old declaration

- **Where:** `nsoh/utilities/textio.py` (about lines 221 to 226; the declaration handling, about lines 112 to 133; the trusted-codec list, about line 74).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** When a file with an encoding declaration is upgraded to UTF-8, the declaration stays, so Python and NSOH then misread it. A declaration naming an undefined codec raises an error despite the never-raises claim. A declaration naming an escape codec silently rewrites backslashes. The trusted prefix for Mac encodings never matches the normalised codec names.

Steps:

1. When the write encoding differs from the declared one, rewrite or remove the declaration line.
2. Treat a declaration that names an unknown or non-text codec as absent, and continue down the detection chain.
3. Correct the trusted-prefix entry for Mac encodings to match the normalised spelling.

Done when: the reviewer's cases round-trip correctly and none raises.

---

## Part 9. Notebooks

### 9.1 Notebooks execute in a temporary directory

- **Where:** `nsoh/adapters/notebook.py` (`execute_notebook`, about lines 447 to 464).
- **Evidence:** Reproduced by the reviewer with a real kernel.
- **Problem:** The notebook is copied to a temporary directory and run there. Relative data paths and imports of sibling modules fail.

Steps:

1. Run the kernel with the notebook's own directory as its working directory.
2. Keep the executed copy in a hidden temporary location and remove it afterwards.

Done when: a notebook that opens a relative data file and imports a sibling module executes successfully.

### 9.2 The model never sees cell outputs, and input values are echoed

- **Where:** `nsoh/adapters/notebook.py` (about lines 485 to 488); `nsoh/tools/builtin.py` (`execute_notebook_tool`, about lines 853 to 864).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** A successful run returns only the converter's log. The cell outputs are kept as the first 20,000 raw bytes of the executed file, which may not be valid JSON, and the tool wrapper drops them. That raw data also contains the injected helper cell and the supplied input values in plain text.

Steps:

1. Parse the executed notebook.
2. Remove the injected helper cell.
3. Build a text result with each cell's stream output, error and result, with a size cap per cell.
4. Return that text from the tool.
5. Do not include supplied input values in any returned or stored data.

Done when: executing a notebook that prints a value returns that value to the caller, and no supplied input value appears in the result.

### 9.3 The input helper is injected into every notebook

- **Where:** `nsoh/adapters/notebook.py` (about lines 392 to 413 and 452).
- **Evidence:** Injection reproduced by the reviewer. The resulting failure in a non-Python kernel is from reading.
- **Problem:** A Python helper cell is inserted as the first cell regardless of kernel language, and even when no input values were given.

Steps:

1. Read the kernel language from the notebook metadata.
2. Insert the helper only when the language is Python and input values were supplied.
3. For other kernels with input values, return a not-run result explaining that scripted input is Python-only.
4. Build the helper's embedded values with a representation that survives characters outside the basic plane.

Done when: a notebook with an R kernel executes with no helper cell.

### 9.4 A one-character cell edit rewrites the whole file

- **Where:** `nsoh/adapters/notebook.py` (about lines 87 to 104, 344 and 351).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Every edit re-serialises the document with fixed formatting. Indentation, escaping, number spelling, the trailing newline and the list form of cell source are all changed. Inserting a cell into an older-format notebook adds an id field that makes it invalid.

Steps:

1. On read, detect the file's indentation, whether non-ASCII characters are escaped, whether there is a trailing newline, and whether cell source is a list or a string.
2. On write, reuse all four.
3. Add cell ids only when the notebook's minor format version supports them.
4. Make replace and insert behave the same for the trailing newline.
5. Handle lone surrogates when rendering and replacing cells, so they do not raise.

Done when: a one-character edit to notebooks in three formatting styles produces a diff of a few lines, and an older-format notebook still validates after an insert.

---

## Part 10. Language adapters

### 10.1 Compiler checks reject valid edits

- **Where:** `nsoh/adapters/polyglot.py` (about lines 343 to 356, 381, 413 and 484); `nsoh/verify/checks.py` (`AdapterDiagnosticsVerifier`).
- **Evidence:** Reproduced by the reviewer for C and C++. The TypeScript case is from reading.
- **Problem:** Diagnostics compile one temporary file with only its own directory on the include path. A file that includes a project header fails. Headers with the generic extension are always compiled as C. The verifier treats the failure as blocking, so valid edits are rejected.

Steps:

1. Look for a compile database in the repository and use the file's recorded flags when present.
2. For TypeScript, run the compiler against the project configuration when present.
3. When no project information is available, make the verdict non-blocking and label it as a best-effort check.
4. Fail only on errors located in the edited file.
5. Decide the language of a generic header from neighbouring files or from project information.
6. Catch build timeouts and report them as errors.
7. Check that the MATLAB check command's result is read from its output, since its exit code does not reflect findings.

Done when: an edit to a C file that includes a project header is not rejected.

### 10.2 The C and C++ parser loses whole files

- **Where:** `nsoh/adapters/polyglot.py` (about lines 96 to 111, 146 to 175 and 471).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** The masker treats every apostrophe as the start of a character literal. A digit separator, an apostrophe in a preprocessor message or a raw string hides the rest of the file, giving zero symbols. Constructors with initialiser lists and functions with attributes are misnamed. Forward declarations are reported as classes.

Steps:

1. Skip preprocessor lines in the masker.
2. Recognise digit separators and raw string literals.
3. Take the first declarator before an initialiser list or attribute, not the last name followed by a parenthesis.
4. Do not report forward declarations or variable declarations as class definitions.
5. Report the line of the declaration itself, not a preceding blank line.

Done when: the reviewer's example files each yield the correct symbols.

### 10.3 JavaScript and TypeScript symbols come from unmasked text

- **Where:** `nsoh/adapters/polyglot.py` (about lines 53 to 60, 254 to 256 and 331 to 332).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Patterns run on raw text, so words in comments become classes and functions. A pattern that spans statements misattributes arrow functions in code without semicolons. Generators, single-parameter arrows, class methods and typed arrows are missed. Every symbol's end line equals its start line.

Steps:

1. Mask comments and strings before matching.
2. Limit the arrow-function pattern to balanced parentheses on the same statement.
3. Add patterns for generators, bare-parameter arrows, class methods and arrows with type annotations.
4. Mark symbol ranges as unknown where the end cannot be determined, and make tools that page by range handle that.

Done when: the reviewer's examples yield the right symbols and no symbols from comments.

### 10.4 The MATLAB function pattern is wrong and slow

- **Where:** `nsoh/adapters/polyglot.py` (about line 527).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** The optional output group can cross lines, so a function with no outputs is named after an identifier in its body. On files with few equals signs the pattern takes quadratic time: 45 seconds for a 254 KB file.

Steps:

1. Restrict every part of the pattern to a single line.
2. Report the line of the function keyword.
3. Add a timing test with a large generated file.

Done when: the reviewer's examples yield the declared names and the timing test finishes in well under a second.

### 10.5 Three quadratic code paths

- **Where:** `nsoh/adapters/python_adapter.py` (about lines 26 to 37); `nsoh/adapters/polyglot.py` (about lines 58 and 215 to 216); `nsoh/patching/edits.py` (`_closest`, about lines 44 to 52); `nsoh/index/store.py` (about lines 114 and 118).
- **Evidence:** Reproduced by the reviewer with timings.
- **Problem:** The Python adapter re-walks the whole tree for every definition. The C parser counts newlines from the start of the file for every symbol. The closest-match hint compares against every window of a large file. The index parses each adapter file twice.

Steps:

1. Walk the Python tree once, tracking parents as you go.
2. Build a table of line start offsets once and look positions up by binary search.
3. Pre-filter closest-match candidates by a cheap test before the expensive comparison, and cap the file size for which hints are computed.
4. Parse each file once in the index and reuse the result.

Done when: the reviewer's three large inputs each finish in a few seconds.

### 10.6 Adapters decode subprocess output with the locale

- **Where:** `nsoh/adapters/polyglot.py` (about lines 288, 296, 350, 355, 395, 414, 460, 485 and 544); `nsoh/adapters/python_adapter.py` (about lines 45 to 46).
- **Evidence:** Reproduced by the reviewer under an ASCII locale. Behaviour on real Windows is from reading.
- **Problem:** These calls ask the subprocess layer for text, which decodes with the locale. Output containing bytes outside the locale raises an error. This is the class of bug the encoding layer was written to remove.

Steps:

1. Capture bytes from every adapter subprocess.
2. Decode with the encoding layer's universal decoder.
3. Encode any text sent to a subprocess explicitly as UTF-8.
4. Add the ASCII-locale simulation as a test.

Done when: the simulation test passes for each adapter.

---

## Part 11. Updater, extension, CI, docs and repository hygiene

### 11.1 The updater is stale and can downgrade the tree

- **Where:** `update_nsoh.py` (about lines 2897 to 2912 and 2959 to 2971); `UPGRADING.md`; `tests/test_updater.py`.
- **Evidence:** Reproduced by the reviewer on throwaway copies.
- **Problem:** The script embeds an older snapshot labelled with the current version. 35 of its 52 files differ from the tree. With the force option it overwrites them, which cut the tool count from 41 to 26 and removed the isolation wrapper and sensitive-file checks, while reporting success.

Steps:

1. Decide whether the updater is still needed. It exists for people upgrading a copied folder from the previous version.
2. If it is not needed, delete it together with its test and the upgrade guide's reference to it.
3. If it is needed, remove it from the main branch and generate it at release time as a release asset.
4. In either case, add a guard: when the installed version already equals the target and a file matches neither the known old hash nor the payload, stop and explain, even with the force option.
5. Add the updater's sidecar and backup name patterns to the ignore file.

Done when: running the documented upgrade command in the current tree changes nothing and says why.

### 11.2 Two applied patch files sit in the repository root, and versions disagree

- **Where:** `notebook-input-kernel-fix.patch`; `nsoh-v0.4.1-windows-compat.patch`; `pyproject.toml`; `nsoh/__init__.py`; `UPGRADING.md`.
- **Evidence:** Reproduced by the reviewer.
- **Problem:** Both patches are already applied in substance. One is named for a version that appears nowhere else. The upgrade guide cites a patch file that is not in the repository and an old test count.

Steps:

1. Delete both patch files.
2. Decide the current version. If the Windows changes were meant to be a new release, raise the version in both places.
3. Read the version from one place so the two cannot drift.
4. Remove the reference to the missing patch and the test count from the upgrade guide.

Done when: the repository root has no patch files and one version number.

### 11.3 The VS Code extension hangs when the harness cannot start

- **Where:** `vscode-extension/extension.js` (about lines 20 to 21 and 56 to 62).
- **Evidence:** Reproduced by the reviewer with a mocked editor API.
- **Problem:** When the process cannot be started, only the error event fires. Pending requests are never rejected, so the progress notification spins forever.

Steps:

1. In the error handler, reject every pending request and clear the pending table.
2. Show an error message that names the configured command and suggests checking the path.
3. Update the status bar to a stopped state.

Done when: with a non-existent command configured, the command fails promptly with a visible message.

### 11.4 Restarting the harness orphans processes

- **Where:** `vscode-extension/extension.js` (about lines 24 to 28, 128 and 132).
- **Evidence:** Reproduced by the reviewer.
- **Problem:** The exit and error handlers refer to a shared process variable. A late exit from the old process clears the handle of the new one. The read buffer is shared between processes. Deactivation kills the process straight after sending shutdown, so the harness never cleans up its sandbox.

Steps:

1. Capture the process in a local variable for each start, and have the handlers act only if the shared variable still refers to that process.
2. Give each process its own read buffer.
3. On deactivation, send shutdown, wait a short time for exit, and only then kill.
4. Fix the path-relative check to compare with a trailing separator, so a sibling folder with a longer name is not treated as inside the root.

Done when: restarting twice leaves exactly one harness process, and deactivating leaves none and no sandbox.

### 11.5 The extension always overrides the context window

- **Where:** `vscode-extension/extension.js` (about line 17); `vscode-extension/package.json` (about lines 28 to 30).
- **Evidence:** From reading.
- **Problem:** The setting defaults to 8,192 and is always passed, overriding the repository's own configuration and the documented default. The command setting can also be overridden by workspace settings.

Steps:

1. Default the window setting to unset, and pass the option only when the user set a value.
2. Mark the command setting as machine-scoped so a workspace cannot choose the binary.

Done when: with no setting, the harness uses the repository's configured window.

### 11.6 Test and CI gaps

- **Where:** `tests/test_session_shell_ui.py`; `tests/test_notebook_real_kernel_input.py`; `.github/workflows/ci.yml`.
- **Evidence:** Reproduced.
- **Problem:** One test runs a command named python, which fails where only python3 exists. The real-kernel notebook tests (six on current main) are skipped everywhere because CI does not install the notebook extra. The shell tests disable the isolation wrapper. CI lints with a very small rule set and tests only up to Python 3.12.

Steps:

1. Build test commands from the running interpreter's path, not a bare program name.
2. Add a CI job that installs the notebook extra and registers the kernel, so the kernel tests run.
3. Add a CI job with Bubblewrap installed for the integration test in item 3.1.
4. Add newer Python versions to the test matrix.
5. Widen the lint rule set gradually; start with unused imports and unused variables, which currently have a handful of hits.
6. Add direct tests for modules that have none, starting with `nsoh/utilities/sensitive.py`, `nsoh/core/symbolbook.py` and `nsoh/cli.py`.

Done when: CI shows zero skipped kernel tests in the notebook job and a passing isolation test in the Bubblewrap job.

### 11.7 README and repository hygiene

- **Where:** `README.md`; the parent directory of the repository.
- **Evidence:** Reproduced.
- **Problem:** The README states 18 and 24 tools where there are 41, and 75 and 113 tests where there are 261. Several limits it describes are out of date. The parent directory is itself an empty git repository with the project untracked inside it.

Steps:

1. Remove hard-coded counts from the README, or generate them.
2. Update the sections on shell isolation, the read-only classifier and verification strength after Parts 1 to 3 are done.
3. Confirm the outer git repository in the parent directory has no commits, then remove its git directory. It is the layout that triggers item 1.2 for any project without its own repository.
4. Have the init command add the state directory to the target repository's ignore file, or at least check and warn.

Done when: the README matches the code and the parent directory is no longer a repository.

---

## Part 12. Small fixes

Each of these is a one-step change.

1. `nsoh/core/apcm.py` about line 525 and `nsoh/verify/checks.py` about lines 80 to 81: the output contains a literal backslash followed by the letter n. Use a real newline. Also remove the stray bare decorator name near line 573 of `nsoh/core/apcm.py`.
2. `nsoh/core/repl.py` about lines 221 and 605: a focus or attachment range starting at line zero attaches nothing. Clamp the start to one.
3. `nsoh/core/repl.py` about lines 398 to 400: a step limit of zero or a non-number is silently ignored. Print a usage message.
4. `nsoh/core/repl.py` about line 611: the model list stars every tag with the same base name. Compare the full tag.
5. `nsoh/index/spec.py` about lines 34 to 38: the specification check ignores inherited constructors and reports false errors. Resolve the constructor through the class hierarchy, and skip the check when it cannot be resolved.
6. `nsoh/retrieval/structured.py` about lines 89 to 101: the tests expansion adds ids that are always discarded. Expand to test functions, or render test files as cards.
7. `nsoh/patching/sandbox.py` about lines 134 to 136: a filename containing spaces is followed by a tab in the diff header, so the changed-range lookup misses and the whole file is linted. Strip the trailing tab.
8. `nsoh/zenith.py` about lines 35 to 45: the gate leaves its temporary patch file behind, never closes its index, and names its sandbox by the clock second. Delete the file and close the index on every path, and add a random suffix to the name.
9. `nsoh/verify/checks.py` about lines 221 to 223: replacing the interpreter name changes the constitution's own list in place. Copy the list first.
10. `nsoh/index/symbols.py` about lines 154 and 170: property setters, overloads and conditional definitions share one id and the last wins. Give repeated definitions distinct ids or merge their ranges.
11. `nsoh/retrieval/hybrid.py` about lines 57 to 58: one failed embedding batch disables dense retrieval for the session and leaves a transaction open. Commit what succeeded and continue; also key cached vectors by embedding model.
12. `nsoh/memory/ledger.py` about line 86: the recency term outweighs relevance once ids differ by more than a thousand, and facts are returned with zero overlap. Normalise recency and require some overlap.
13. `nsoh/orchestrator/machine.py` about line 206: removals are allowed whenever the goal text contains the letters of remove or delete. Require an explicit flag or a whole-word match.
14. `nsoh/profiles/chimera/contracts/param_accounting.py` about lines 12 and 17: the checks pass when the method they test has been deleted. Fail when the method is missing.
15. `nsoh/core/ui.py` about line 437: the permission prompt shows a different rule name from the one stored. Show the stored rule.
16. `nsoh/cli.py` about line 194 and `nsoh/core/ui.py` about line 124: the no-colour option also disables line editing, completion and the spinner. Separate colour from interactivity.
17. `nsoh/utilities/telemetry.py` about line 66: a missing prompt token count becomes zero and understates usage. Treat it as unknown.
18. `nsoh/core/agent.py` about line 625: the note about skipped batched calls is added after the step is saved, so it is lost. Add it before saving.
19. `nsoh/core/prompting.py` about lines 125 to 126 and `nsoh/core/toolbook.py` about lines 198 to 201: learned examples are cut in the middle of their JSON and change the stable prompt prefix. Shorten the values, not the serialised text, and use fixed examples for mutating tools.
20. `nsoh/core/input_broker.py`: on timeout only the direct child is killed. Start the child in its own process group and kill the group.
21. `nsoh/tools/builtin.py` (`list_dir`, about lines 484 to 495): entries are made relative to an unresolved root while the base is resolved, which fails when the sandbox path contains a symlink. Resolve the root once and use it for both. Evidence for this one is from reading.
22. `nsoh/tools/builtin.py` (`execute_language`): files created by an executed program are left uncommitted in the sandbox. Reset or adopt them after the run, as the shell tool does.
23. `nsoh/tools/builtin.py` (`grep`): a model-supplied pattern can take unbounded time. Add a per-file time limit or a pattern-length cap.
