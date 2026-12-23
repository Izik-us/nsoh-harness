# WEB PROGRESS

Resume file. Requirements and the ordered step list: WEB_TRACE.md. Working rules: WEB_EXEC_PROTOCOL.md.

## Decisions
- (none yet; record only choices the human made or that the spec leaves open)

## Baseline
- (step S01 fills this: the pass/fail counts and failing test ids of ONE full-suite run made before any change)

## File plan
- (step S02 fills this: one line per file the spec names, with its exact repository path)

## Progress
- (one line per step, added when the step is finished: `- [Wn] Sxx: what changed | files: ... | tests: ... | status: done`)

## Next step
- Run `python -m pytest tests/test_web_trace.py -q -s -k next_step -p no:cacheprovider`; it prints the exact step. The first one is S01.

## HARD RULES VERIFICATION
(Leave this section empty. It is filled in step S41 only.)
