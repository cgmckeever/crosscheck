#!/usr/bin/env bash
# Shared cumulative in-loop acceptance suite for PRD-A CrossCheck (E1–E4, frozen).
# Run from the root of the crosscheck working checkout.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(pwd)"

echo "==> [acceptance:all] Running stdlib unittest suite"
PYTHONPATH="$REPO_ROOT" python3 -m unittest discover -s tests

SKIP_UNITTEST=1 "$SCRIPT_DIR/e1.sh"
SKIP_UNITTEST=1 "$SCRIPT_DIR/e2.sh"
SKIP_UNITTEST=1 "$SCRIPT_DIR/e3.sh"
SKIP_UNITTEST=1 "$SCRIPT_DIR/e4.sh"

echo ""
echo "ACCEPTANCE PASS"
