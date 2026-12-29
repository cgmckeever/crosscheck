#!/bin/sh
# Twilio SMS alert adapter template for CrossCheck.
# Usage:
#   export TWILIO_ACCOUNT_SID="AC..."
#   export TWILIO_AUTH_TOKEN="..."
#   export TWILIO_FROM="+15550001111"
#   export TWILIO_TO="+15550002222"
#   crosscheck run <line-id> --notify-cmd "sh examples/notify-twilio.sh"

set -eu

: "${TWILIO_ACCOUNT_SID:?TWILIO_ACCOUNT_SID is required}"
: "${TWILIO_AUTH_TOKEN:?TWILIO_AUTH_TOKEN is required}"
: "${TWILIO_FROM:?TWILIO_FROM is required}"
: "${TWILIO_TO:?TWILIO_TO is required}"

PAYLOAD="$(cat)"

SMS_BODY="$(python3 -c '
import json, sys
e = json.loads(sys.argv[1])
print(f"CrossCheck {e.get(\"event\")}: {e.get(\"title\")} - {e.get(\"summary\")}"[:160])
' "$PAYLOAD")"

curl -fsS -X POST \
  "https://api.twilio.com/2010-04-01/Accounts/${TWILIO_ACCOUNT_SID}/Messages.json" \
  --data-urlencode "From=${TWILIO_FROM}" \
  --data-urlencode "To=${TWILIO_TO}" \
  --data-urlencode "Body=${SMS_BODY}" \
  -u "${TWILIO_ACCOUNT_SID}:${TWILIO_AUTH_TOKEN}" >/dev/null
