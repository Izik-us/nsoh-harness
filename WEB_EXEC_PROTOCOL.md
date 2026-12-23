# EXECUTION PROTOCOL: implementing WEB_ACCESS_SPEC.md in STRICT MODE

WEB_ACCESS_SPEC.md is a contract. "Word for word" means: every sentence of it is a requirement, every name, number, flag,
string and enum value in it is used exactly as written, nothing in it is skipped, shortened, replaced or reordered, and
nothing that is not in it is added. This protocol says HOW you work. Re-read it at the start of every message, after
`/resume`, and after `/compact`. Do not trust your memory of it.

## 1. The files (all paths are relative to the repository root, which is also your working directory)
| file | role | you may |
|---|---|---|
| `WEB_ACCESS_SPEC.md` | the contract | read only |
| `WEB_TRACE.md` | one row per requirement + the ordered STEP LIST | edit status lines only |
| `WEB_PROGRESS.md` | resume log: `## Decisions`, `## Baseline`, `## File plan`, `## Progress`, `## Next step`, `## HARD RULES VERIFICATION` | edit |
| `tests/test_web_trace.py`, `scripts/webtrace.py` | the judge | never touch |
| `WEB_EXEC_PROTOCOL.md` | this file | read only |
| `nsoh/web/*.py`, `tests/test_web_*.py`, `tests/fixtures/web/*` | the work | create and edit, only as the current step says |

## 2. Every message: do exactly ONE step
1. `read_file(path="WEB_EXEC_PROTOCOL.md")`.
2. `shell(command="python -m pytest tests/test_web_trace.py -q -s -k next_step -p no:cacheprovider")`. It prints your step: the spec lines,
   the files and symbols to READ, the files to EDIT, the tests to VERIFY with, the ledger rows it CLOSES, and HOW to do it in order.
   It prints `WHY THIS STEP`. If that says the rows are DONE but the Progress line is missing, only append that line.
3. READ: make exactly the `read_symbol(symbol=...)` / `read_file(path=...)` calls listed, nothing else. For the spec lines use
   `read_file(path="WEB_ACCESS_SPEC.md", start=<first>, end=<last>)` with the numbers printed under SPEC. The ledger lines it lists are NOT optional:
   the harness refuses an edit of lines you were not shown (`READ FIRST`). If you still get `READ FIRST`, make the read_file call the message names, then repeat the same edit.
4. WRITE THE TEST FIRST in the test file named under EDIT, one test per clause of every row the step closes, then
   `run_tests(paths=["<that test file>"])` and see it go red for the right reason (the first test of a new module is enough).
5. EDIT the listed source files with small `edit` / `write_file` calls (at most 120 changed lines per call, files under 300 lines).
   Never edit a file that is not listed under EDIT.
6. `run_tests` on the VERIFY files until green. No new failures compared with `## Baseline` in WEB_PROGRESS.md.
7. Close the rows (section 3), append the Progress line, run `run_tests(paths=["tests/test_web_trace.py"])`.
8. Print the FINISH line (`STEP Sxx COMPLETE. Run /apply`, or `PHASE Wn COMPLETE. Run /apply, then tell me to continue.` for a gate step) and STOP.
   Do not start the next step: the human starts it with a new message.

## 3. How to close a row
Call `edit(title="close NET-03", edits=[{"file": "WEB_TRACE.md", "search": "<the exact current status line>", "replace": "<the new status line>"}])`. Example:
search:  `[NET-03] W2 STATUS: TODO | EVIDENCE: -`
replace: `[NET-03] W2 STATUS: DONE | EVIDENCE: impl=nsoh/web/net.py::safe_fetch; test=tests/test_web_net.py::test_redirect_limit; test=tests/test_web_net.py::test_https_downgrade_refused`
Evidence rules are at the top of WEB_TRACE.md: `impl=` and `test=` must exist (checked by a program), a row with CLAUSES needs one different
test per clause, `note=` contains no semicolons. `grep` for the symbol and the test name before you write them: invented evidence fails the judge.
Close each row on its own, and run the judge (step 7) after the LAST row of the step at the latest.

## 4. Gate steps (S03, S07, S12, S16, S19, S24, S28, S34, S37, S42)
The step text lists the five gate actions. A gate passes only if `NSOH_TRACE_PHASE=Wn python -m pytest tests/test_web_trace.py -q -p no:cacheprovider`
passes (every row due by that phase is DONE, `__version__` unchanged, protected files unchanged, no stubs in `nsoh/web/`). Set the gate row (PHS-xx) to DONE
only AFTER that passes, with `gate=Wn`.

## 5. What is never acceptable
- Skipping, shortening, simplifying, merging or postponing a requirement; "optional", "for brevity", "later", "out of scope", "not needed",
  "good enough", "placeholder", "stub". If a row looks impossible or two rows conflict, quote them and call `ask_user`; set the row BLOCKED with `reason=`.
- Conditional requirements ("if set", "if on PATH", "when off") mean both branches are built and both are tested.
- Changing a name, signature, argument, file name, enum value, default, limit or message text that the spec gives. Exact paths only:
  `nsoh/web/net.py`, never `net.py`; `nsoh/tools/registry.py`, never `tools/registry.py`.
- Adding anything the spec does not ask for. Search providers are exactly those of spec section 3.3; never Google or Bing.
- Ticking the HARD RULES checklist before step S41. Writing a Progress line before the tests ran.
- Touching `WEB_ACCESS_SPEC.md`, `WEB_TRACE.md` (other than status lines), `tests/test_web_trace.py`, `scripts/webtrace.py`, the protected files of hard
  rule 4, existing tests, `known_failures`, `__version__`, `.nsoh/`.
- Claiming something works live. Your sandbox has no network; claim only what a test proves.
- Starting a module before its phase, or creating any file in `nsoh/web/` that the spec's module table does not list.

## 6. When a write is rejected
A rejected write is rolled back: NOTHING you sent exists. Read the `[contracts]` / `reason` / `what to do` lines and the `NOT APPLIED` line,
and fix exactly that. If the message says a module is too early, you are on the wrong step: run the `next_step` command again.
Never send the same edit twice. After the second identical rejection call `ask_user` and quote the reason.

## 7. Small-model discipline
- Your window is small. Re-read the exact lines you need each time; do not carry the spec in your head.
- If a path you try is "not a file inside the repository", you left out a directory: paths start at the repository root (`nsoh/...`, `tests/...`).
- One row, one test, one edit, one status change. If a tool call is rejected, read the whole message and `tool_help(<tool>)`.
- Long output is stored: use `recall_step(n, part=k)` instead of re-running commands. If you are unsure a row is finished, it is not.

## 8. Resume after any interruption
Do section 2 again from the top. `WEB_PROGRESS.md` and the status lines are the only truth about what is done, and the judge checks that they tell the truth.
