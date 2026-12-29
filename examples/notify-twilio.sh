#!/bin/sh
# Text CrossCheck events through Twilio. A template; this one goes online and costs money.
#
#   export TWILIO_ACCOUNT_SID=... TWILIO_AUTH_TOKEN=... TWILIO_FROM=... TWILIO_TO=...
#   crosscheck run LINE_ID --notify-cmd "sh examples/notify-twilio.sh"
set -eu
: "${TWILIO_ACCOUNT_SID:?set TWILIO_ACCOUNT_SID}"
: "${TWILIO_AUTH_TOKEN:?set TWILIO_AUTH_TOKEN}"
: "${TWILIO_FROM:?set TWILIO_FROM}"
: "${TWILIO_TO:?set TWILIO_TO}"

body=$(python3 -c '
import json, sys
event = json.load(sys.stdin)
text = "CrossCheck {}: {}. {}".format(event["event"], event["title"], event["recommended_action"])
print(text[:300])
')

# The token goes through a config on stdin, so it never shows up in the process list.
curl --silent --show-error --fail --max-time 4 --output /dev/null --config - \
    --data-urlencode "From=$TWILIO_FROM" \
    --data-urlencode "To=$TWILIO_TO" \
    --data-urlencode "Body=$body" \
    "https://api.twilio.com/2010-04-01/Accounts/$TWILIO_ACCOUNT_SID/Messages.json" <<CONFIG
user = "$TWILIO_ACCOUNT_SID:$TWILIO_AUTH_TOKEN"
CONFIG
