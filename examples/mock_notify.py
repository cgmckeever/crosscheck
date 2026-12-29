#!/usr/bin/env python3
"""Offline stdlib mock notify receiver for CrossCheck.

Reads one notification JSON object from stdin and appends it as JSONL to
CROSSCHECK_NOTIFY_LOG (if set) or prints a one-line summary to stderr.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    raw = sys.stdin.read()
    event = json.loads(raw)
    log_path = os.environ.get("CROSSCHECK_NOTIFY_LOG")
    if log_path:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True) + "\n")
    else:
        sys.stderr.write(
            f"[crosscheck notify] {event.get('event')}: {event.get('title')}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
