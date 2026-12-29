#!/bin/sh
# Template: post CrossCheck alerts to a Slack incoming webhook. Needs `curl` and
# `python3`. It sends the alert's title, summary and reply command to Slack.
#
#   export SLACK_WEBHOOK_URL='https://hooks.slack.com/services/...'
#   export CROSSCHECK_NOTIFY_CMD=/path/to/examples/notify-slack.sh
set -eu
: "${SLACK_WEBHOOK_URL:?set SLACK_WEBHOOK_URL to your webhook}"

body=$(python3 -c '
import json, sys

event = json.load(sys.stdin)
text = "[{event}] {title}\n{summary}\n{recommended_action}\n{reply_cmd}".format(**event)
# Slack reads &, < and > as markup, which could turn alert text into links or mentions.
text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
print(json.dumps({"text": text}))
')

# The webhook URL is a secret. Passing it on stdin keeps it out of the process list.
printf 'url = "%s"\n' "$SLACK_WEBHOOK_URL" |
    curl --config - --silent --show-error --fail --max-time 4 --output /dev/null \
        --header 'Content-Type: application/json' --data "$body"
