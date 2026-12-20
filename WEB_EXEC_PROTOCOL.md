# EXECUTION PROTOCOL: implementing WEB_ACCESS_SPEC.md in STRICT MODE

WEB_ACCESS_SPEC.md is a contract. "Word for word" means: every sentence of it is a requirement, every name, number, flag,
string and enum value in it is used exactly as written, nothing in it is skipped, shortened, replaced or reordered, and
nothing that is not in it is added. This protocol says HOW you work. Re-read it at the start of every session, after
`/resume`, after `/compact`, and at the start of every phase. Do not trust your memory of it.

## 1. The files
| file | role | you may |
|---|---|---|
| WEB_ACCESS_SPEC.md | the contract | read only |
| WEB_TRACE.md | one row per requirement, in the spec's words, with a status line | edit status lines only |
| WEB_PROGRESS.md | resume log: Decisions, Baseline, File plan, Progress, Next step | edit |
| tests/test_web_trace.py + scripts/webtrace.py | the judge: checks the ledger, your evidence and the phase order | never touch |
| WEB_EXEC_PROTOCOL.md | this file | read only |

## 2. Start-of-session routine (every time)
1. `read_file WEB_EXEC_PROTOCOL.md` (all of it), then `read_file WEB_PROGRESS.md`.
2. Find the current phase = the lowest phase with an open row. Use `grep(pattern="\\] W0 STATUS: (TODO|BLOCKED)", glob="WEB_TRACE.md")`
   and repeat with W1, W2, ... until one returns rows. Never work on a phase whose earlier gate is not DONE.
3. Say in one line: `Phase Wn, <k> open rows: <ids>`.

## 3. The phase loop (for phase Wn)
A. **Read the contract for this phase.** Read the phase's row in spec section 4 and every spec section its rows come from,
   using the SPEC MAP at the top of WEB_TRACE.md, at most 120 lines per `read_file` call. Do not work from a summary.
B. **List the rows.** `grep(pattern="\\] Wn STATUS", glob="WEB_TRACE.md")`, then `read_file` WEB_TRACE.md around them to
   read each REQ and CLAUSES line in full. Work through the rows in ledger order.
C. **For each row:**
   1. Quote the REQ line in your thought, word for word.
   2. List every item inside it: each clause, each enumerated value, each number, each name, each "never"/"only"/"must".
      Each item gets its own test, including the boundary of every number (limit, limit-1, limit+1).
   3. Write the test first, in a new file `tests/test_web_<module>.py`. Run it with `run_tests` and confirm it fails
      for the right reason before you implement (first row of each module is enough; later rows may go straight on).
   4. Implement with the smallest `edit` / `write_file` (read before you edit; use `tool_help` if a call is rejected).
   5. Run the new tests until they pass, then the whole file's tests.
   6. Only now set the row's status line (section 4 below). One row at a time, never in bulk.
   7. Immediately run `run_tests(paths=["tests/test_web_trace.py"])`. If it fails, your evidence or status line is wrong: fix it now, before the next row.
D. **Gate for the phase** (all of it, in this order):
   1. `run_tests(paths=["tests/test_web_trace.py"])` passes.
   2. `shell` with `NSOH_TRACE_PHASE=Wn python -m pytest tests/test_web_trace.py -q -p no:cacheprovider` passes.
   3. Full suite via `run_tests`: no new failures compared with the Baseline in WEB_PROGRESS.md.
   4. Set the phase's gate row (PHS-<n+1>) to DONE with `gate=Wn`, and update `## Progress` and `## Next step`.
   5. `remember` with the note `WEB Wn done: <what exists now>`.
   6. Print exactly: `PHASE Wn COMPLETE. Run /apply, then tell me to continue.` and STOP. Do not start Wn+1.

## 4. How to mark a row
Use `edit` with `search` = the exact current status line and `replace` = the new status line, for example
search:  `[NET-03] W2 STATUS: TODO | EVIDENCE: -`
replace: `[NET-03] W2 STATUS: DONE | EVIDENCE: impl=nsoh/web/net.py::safe_fetch; test=tests/test_web_net.py::test_redirect_limit; test=tests/test_web_net.py::test_https_downgrade_refused`
Evidence rules are at the top of WEB_TRACE.md. Before writing evidence, `grep` for the symbol and the test name and run the
test: evidence is checked by a program and invented evidence fails the suite. Notes (`note=`) contain no semicolons.

## 5. What is never acceptable
- Skipping, shortening, simplifying, merging or postponing a requirement; "optional", "for brevity", "later", "out of scope",
  "not needed", "good enough", "placeholder", "stub". If you think a row is impossible or contradicts another row, quote both
  and call `ask_user`; leave the row TODO or set it BLOCKED with `reason=`. Do not invent a workaround.
- Conditional requirements ("if set", "if on PATH", "when off") mean both branches are built and both are tested.
- Changing a name, signature, argument, file name, enum value, default, limit or message text that the spec gives.
- Adding anything the spec does not ask for (extra providers, extra tools, extra options, extra files other than tests and
  fixtures). In particular: search providers are exactly those of section 3.3; never Google or Bing.
- Ticking the HARD RULES checklist, or any "all verified" claim, before W9. Writing a Progress line before the tests ran.
- Touching WEB_ACCESS_SPEC.md, WEB_TRACE.md (other than status lines), tests/test_web_trace.py, scripts/webtrace.py, the
  protected files named in hard rule 4, existing tests, `known_failures`, `__version__`, `.nsoh/`.
- Claiming something works live. Your sandbox has no network; claim only what a test proves.
- Saying you are done in `final` unless the gate output of section 3D is in this session and passed.

## 6. Small-model discipline
- Your window is small. Do not carry the spec in your head: re-read the exact lines you need, every time.
- One row, one test, one edit, one status change. Keep each edit under 120 changed lines and each new file under 300 lines.
- If a tool call is rejected, read the whole message and `tool_help(<tool>)`, then fix the call. Do not repeat it unchanged.
- Long output is stored: use `recall_step(n, part=k)` instead of re-running commands.
- If you are unsure whether a row is finished, it is not: leave it TODO and test it.

## 7. Resume after any interruption
Run section 2 again. WEB_PROGRESS.md and the ledger are the only truth about what is done; the `STATUS` lines say which rows,
and the judge test says whether they are telling the truth.

## 8. Final audit (W9)
Re-read the spec top to bottom in 120-line windows against the ledger. If you find a requirement that has no row, do NOT add
one: call `ask_user` and quote it. For every row run its test again; then fill the HARD RULES VERIFICATION section of
WEB_PROGRESS.md with one line per rule, each citing the test or check that proves it, and finish with what the human should try first.
