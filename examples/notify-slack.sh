#!/bin/sh
# Post CrossCheck events to a Slack incoming webhook. A template; this one goes online.
#
#   export SLACK_WEBHOOK_URL=...   (keep it out of the repository)
#   crosscheck run LINE_ID --notify-cmd "sh examples/notify-slack.sh"
set -eu
: "${SLACK_WEBHOOK_URL:?set SLACK_WEBHOOK_URL}"

# Report text comes from agents and web pages, so Slack control characters are escaped.
python3 -c '
import json, sys
event = json.load(sys.stdin)
def safe(value):
    return str(value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
lines = ["*" + safe(event["title"]) + "*", safe(event["summary"]), "Next: " + safe(event["recommended_action"])]
if event["reply_cmd"]:
    lines.append("`" + safe(event["reply_cmd"]) + "`")
print(json.dumps({"text": "\n".join(lines)}))
' | {
    # The URL is a secret, so it goes through a config on descriptor 3, not the argument list.
    curl --silent --show-error --fail --max-time 4 --output /dev/null \
        --header "Content-Type: application/json" --data-binary @- --config /dev/fd/3 3<<CONFIG
url = "$SLACK_WEBHOOK_URL"
CONFIG
}
