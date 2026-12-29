#!/usr/bin/env python3
"""Offline stand-in for an alert service: appends each event to a JSON Lines file.

The file is $MOCK_NOTIFY_LOG, or crosscheck-notify.jsonl in the temporary directory.
"""

import json
import os
import sys
import tempfile


def main():
    event = json.load(sys.stdin)
    path = os.environ.get("MOCK_NOTIFY_LOG") or os.path.join(
        tempfile.gettempdir(), "crosscheck-notify.jsonl")
    with open(path, "a", encoding="utf-8") as log:
        log.write(json.dumps(event) + "\n")


if __name__ == "__main__":
    main()
