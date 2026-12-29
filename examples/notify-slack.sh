#!/bin/sh
# CrossCheck notify adapter for a Slack incoming webhook (template: goes online).
#
#   export SLACK_WEBHOOK_URL=...   # keep it out of the repository
#   export CROSSCHECK_NOTIFY_CMD="sh examples/notify-slack.sh"
set -eu
: "${SLACK_WEBHOOK_URL:?set SLACK_WEBHOOK_URL}"

payload=$(python3 -c '
import json, sys

e = json.load(sys.stdin)
lines = ["[{event}] {title}".format(**e), e["summary"], e["recommended_action"]]
if e["reply_cmd"]:
    lines.append("Reply with: " + e["reply_cmd"])
text = "\n".join(lines)
# Slack control characters, so page text cannot create links or mentions.
for a, b in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;")):
    text = text.replace(a, b)
print(json.dumps({"text": text}))
')

# The URL is a secret: pass it on stdin so it does not show up in `ps`.
printf 'url = "%s"\n' "$SLACK_WEBHOOK_URL" |
    curl --config - --fail --silent --show-error --max-time 4 \
        --header "Content-Type: application/json" --data-raw "$payload" >/dev/null
