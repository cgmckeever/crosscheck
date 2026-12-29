#!/bin/sh
# CrossCheck notify adapter for Twilio SMS (template: goes online and costs money).
#
#   export TWILIO_ACCOUNT_SID=... TWILIO_AUTH_TOKEN=... TWILIO_FROM=... TWILIO_TO=...
#   export CROSSCHECK_NOTIFY_CMD="sh examples/notify-twilio.sh"
#
# Only events that need a person are sent. Everything else exits 0 quietly.
set -eu
: "${TWILIO_ACCOUNT_SID:?}" "${TWILIO_AUTH_TOKEN:?}" "${TWILIO_FROM:?}" "${TWILIO_TO:?}"

body=$(python3 -c '
import json, sys

e = json.load(sys.stdin)
if e["event"] in ("checkin_needed", "line_forked", "schedule_paused", "line_stopped"):
    print("CrossCheck {event}: {title}. {summary}".format(**e)[:300])
')
[ -n "$body" ] || exit 0

# Credentials go in on stdin so they do not show up in `ps`.
printf 'user = "%s:%s"\n' "$TWILIO_ACCOUNT_SID" "$TWILIO_AUTH_TOKEN" |
    curl --config - --fail --silent --show-error --max-time 4 \
        --data-urlencode "From=$TWILIO_FROM" \
        --data-urlencode "To=$TWILIO_TO" \
        --data-urlencode "Body=$body" \
        "https://api.twilio.com/2010-04-01/Accounts/$TWILIO_ACCOUNT_SID/Messages.json" >/dev/null
