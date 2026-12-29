#!/bin/sh
# Claude CLI adapter template for `crosscheck run`.
# Usage:
#   crosscheck run <line-id> --worker-cmd "sh examples/claude-worker.sh"
#
# Reads CrossCheck worker stdin JSON, invokes `claude -p --output-format json`,
# and returns a single CrossCheck stdout JSON envelope.

set -eu

MODEL="${CLAUDE_MODEL:-claude-sonnet-4-5}"
INPUT_JSON="$(cat)"

if ! command -v claude >/dev/null 2>&1; then
  printf '{"ok": false, "error": "claude CLI not found in PATH"}\n'
  exit 1
fi

PROMPT="You are a CrossCheck research worker. Read the JSON input below and respond with ONLY a single valid JSON object matching the CrossCheck worker stdout schema (ok, payload or fetch_urls, metrics).

INPUT:
$INPUT_JSON"

RAW_OUT="$(claude -p "$PROMPT" --model "$MODEL" --output-format json)"
printf '%s\n' "$RAW_OUT"
