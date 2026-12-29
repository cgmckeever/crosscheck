#!/bin/sh
# Template: send CrossCheck alerts as SMS through Twilio. Needs `curl` and `python3`.
# It sends the alert's title and summary to Twilio, and each message costs money.
#
#   export TWILIO_ACCOUNT_SID=AC... TWILIO_AUTH_TOKEN=...
#   export TWILIO_FROM=+15550001111 TWILIO_TO=+15550002222
#   export CROSSCHECK_NOTIFY_CMD=/path/to/examples/notify-twilio.sh
set -eu
: "${TWILIO_ACCOUNT_SID:?}" "${TWILIO_AUTH_TOKEN:?}" "${TWILIO_FROM:?}" "${TWILIO_TO:?}"

text=$(python3 -c '
import json, sys

event = json.load(sys.stdin)
print("CrossCheck {event}: {title}. {summary}".format(**event)[:300])
')

# Passing the credentials on stdin keeps them out of the process list.
printf 'user = "%s:%s"\n' "$TWILIO_ACCOUNT_SID" "$TWILIO_AUTH_TOKEN" |
    curl --config - --silent --show-error --fail --max-time 4 --output /dev/null \
        --data-urlencode "From=$TWILIO_FROM" \
        --data-urlencode "To=$TWILIO_TO" \
        --data-urlencode "Body=$text" \
        "https://api.twilio.com/2010-04-01/Accounts/$TWILIO_ACCOUNT_SID/Messages.json"
