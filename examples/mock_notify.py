#!/usr/bin/env python3
"""Offline notification receiver: appends each event to a JSON Lines file.

    --notify-cmd "python3 examples/mock_notify.py /tmp/events.jsonl"

Without a path it checks the event and discards it.
"""

import json
import sys


def main():
    event = json.load(sys.stdin)
    line = json.dumps({key: event[key] for key in sorted(event)})
    if len(sys.argv) > 1:
        with open(sys.argv[1], "a", encoding="utf-8") as log:
            log.write(line + "\n")


if __name__ == "__main__":
    main()
