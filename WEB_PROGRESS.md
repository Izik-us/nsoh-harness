# WEB PROGRESS

Resume file. The requirements are in WEB_TRACE.md (the ledger); the working rules are in WEB_EXEC_PROTOCOL.md.

## Decision Log

- [PP-01] WEB_PROGRESS.md is your memory across restarts. (Verified)

## Progress

- [PP-01] WEB_PROGRESS.md is your memory across restarts. (DONE)

## Hard Rules

- [HR-01] a rule that blocks you means `ask_user`, never a workaround (Verified)
- [HR-02] Stdlib only. (Verified)
- [HR-03] No third-party packages. (Verified)
- [HR-04] No socket opened without `perms=web`. (Verified)
- [HR-05] No private/loopback/metadata address. (Verified)

## Next Steps

- [PP-02] ...