#!/usr/bin/env python3
"""Offline notify receiver: appends each event to a JSON Lines file.

    --notify-cmd "python3 examples/mock_notify.py /tmp/crosscheck-events.jsonl"

Without a path it writes one readable line to stderr, which is handy when you
pipe an event in by hand (CrossCheck itself does not show a notifier's output).
"""

import json
import sys


def main():
    event = json.load(sys.stdin)
    if len(sys.argv) > 1:
        with open(sys.argv[1], "a", encoding="utf-8") as log:
            log.write(json.dumps(event) + "\n")
    else:
        print(f"[{event['event']}] {event['title']}: {event['summary']}", file=sys.stderr)


if __name__ == "__main__":
    main()
