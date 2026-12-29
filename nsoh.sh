#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Prefer the project's venv backend if present.
if [[ -x "$ROOT/.venv/bin/nsoh" ]]; then
  NSOH_CMD="$ROOT/.venv/bin/nsoh"
elif command -v nsoh >/dev/null 2>&1; then
  NSOH_CMD="nsoh"
else
  NSOH_CMD="python3 -m nsoh"
fi

cd "$ROOT/tui"
exec go run . --cmd "$NSOH_CMD" "$@"
