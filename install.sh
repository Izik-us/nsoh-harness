#!/usr/bin/env bash
set -euo pipefail

# NSOH install script (Linux/macOS).
# Installs the Python harness (editable) and builds the Go TUI.

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON:-python3}"
VENV_DIR="${VENV_DIR:-$ROOT/.venv}"
INSTALL_DEV="${INSTALL_DEV:-1}"
BUILD_TUI="${BUILD_TUI:-1}"

echo "==> NSOH install"
echo "    root: $ROOT"

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "error: python3 not found (set PYTHON=/path/to/python3)" >&2
  exit 1
fi

if [ ! -d "$VENV_DIR" ]; then
  echo "==> Creating virtualenv: $VENV_DIR"
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

echo "==> Upgrading pip"
python -m pip install --upgrade pip >/dev/null

if [ "$INSTALL_DEV" = "1" ]; then
  echo "==> Installing nsoh (editable, dev deps)"
  python -m pip install -e ".[dev]"
else
  echo "==> Installing nsoh (editable)"
  python -m pip install -e .
fi

chmod +x "$ROOT/nsoh.sh" "$ROOT/install.sh" 2>/dev/null || true

if [ "$BUILD_TUI" = "1" ]; then
  if command -v go >/dev/null 2>&1; then
    echo "==> Building Go TUI"
    (cd "$ROOT/tui" && go build -o nsoh-tui .)
    echo "    built: $ROOT/tui/nsoh-tui"
  else
    echo "==> Skipping TUI build (go not found). Install Go to build the TUI."
  fi
else
  echo "==> Skipping TUI build (BUILD_TUI=$BUILD_TUI)"
fi

echo
echo "==> Done."
echo "    activate: source $VENV_DIR/bin/activate"
echo "    cli:      nsoh --help"
echo "    tui:      ./nsoh.sh"
echo "    connect:  ./nsoh.sh connect"
