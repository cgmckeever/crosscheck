#!/bin/sh
# Slack Incoming Webhook notification adapter template for CrossCheck.
# Usage:
#   export SLACK_WEBHOOK_URL="https://hooks.slack.com/services/XXX/YYY/ZZZ"
#   crosscheck run <line-id> --notify-cmd "sh examples/notify-slack.sh"

set -eu

if [ -z "${SLACK_WEBHOOK_URL:-}" ]; then
  echo "SLACK_WEBHOOK_URL is not set" >&2
  exit 1
fi

PAYLOAD="$(cat)"

SLACK_BODY="$(python3 -c '
import json, sys
e = json.loads(sys.argv[1])
text = (
    f"*CrossCheck [{e.get(\"event\")}]*: {e.get(\"title\")}\n"
    f"{e.get(\"summary\")}\n"
    f"Recommended: {e.get(\"recommended_action\")}\n"
    f"`{e.get(\"reply_cmd\")}`"
)
print(json.dumps({"text": text}))
' "$PAYLOAD")"

curl -fsS -X POST \
  -H "Content-type: application/json" \
  --data "$SLACK_BODY" \
  "$SLACK_WEBHOOK_URL" >/dev/null
