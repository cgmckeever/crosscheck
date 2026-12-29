"""Black-box notify adapter: one JSON event on stdin, every attempt logged."""

import json
import os
import shlex
import sqlite3
import sys

from . import procs
from . import validate as v

DEFAULT_TIMEOUT = 5.0


class Notifier:
    def __init__(self, command, timeout=DEFAULT_TIMEOUT):
        self.command, self.timeout, self.sent = command, timeout, 0

    def deliver(self, store, event):
        """Send one event. Never raises for a broken notifier."""
        payload = json.dumps(event)
        result = procs.run(self.command, payload.encode("utf-8"), self.timeout)
        status = "sent" if result.status == "ok" else result.status
        self.sent += status == "sent"
        try:
            store.db.execute(
                "INSERT INTO notifications (event, line_id, payload, status, exit_code, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (event["event"], event["line_id"], payload, status, result.exit_code,
                 store.stamp()),
            )
        except sqlite3.Error as e:
            print(f"warning: could not log notification: {e}", file=sys.stderr)
        if status != "sent":
            print(f"warning: notify {event['event']} {status}: {result.detail}", file=sys.stderr)


def configure(store, command=None, timeout=DEFAULT_TIMEOUT):
    """Attach a notifier: explicit command first, then CROSSCHECK_NOTIFY_CMD."""
    v.seconds(timeout, "--notify-timeout")
    command = command or os.environ.get("CROSSCHECK_NOTIFY_CMD")
    store.notifier = Notifier(command, timeout) if command and command.strip() else None


def add_arguments(parser):
    parser.add_argument("--notify-cmd", metavar="CMD",
                        help="command that receives events as JSON on stdin"
                             " (or CROSSCHECK_NOTIFY_CMD)")
    parser.add_argument("--notify-timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SEC")


def queue(store, event, line_id, title, summary, recommended_action, *, task_id=None,
          report_id=None, reply=None):
    """Queue an event for delivery after the current transaction commits.

    reply is (checkin_id, action) when a human can answer with one command.
    """
    reply_cmd = None
    if reply:
        reply_cmd = shlex.join(["python3", "-m", "crosscheck", "--root", str(store.root),
                                "checkin", "approve", reply[0], "--action", reply[1]])
    store.queue_event({
        "event": event, "timestamp": store.stamp(), "line_id": line_id, "task_id": task_id,
        "report_id": report_id, "parent_line_id": store.line(line_id)["parent_line_id"],
        "title": title, "summary": summary, "recommended_action": recommended_action,
        "reply_cmd": reply_cmd,
    })
