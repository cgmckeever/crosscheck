"""Best-effort alerts: one JSON event piped to an operator-supplied command."""

import contextlib
import json
import os
import shlex
import sqlite3
from datetime import datetime

from .clock import format_utc
from .process import run_command
from .store import Store, new_id

TIMEOUT_SECONDS = 5.0


class Notifier:
    """Sends events to `command`, or to $CROSSCHECK_NOTIFY_CMD if that is None."""

    def __init__(self, command: str | None = None, timeout: float | None = None):
        if command is None:
            command = os.environ.get("CROSSCHECK_NOTIFY_CMD", "")
        self.command = command
        self.timeout = TIMEOUT_SECONDS if timeout is None else timeout
        self.sent = 0

    def send(
        self, store: Store, now: datetime, *, event: str, line_id: str, title: str,
        summary: str, recommended_action: str, reply_args: list[str],
        task_id: str | None = None, report_id: str | None = None,
        parent_line_id: str | None = None,
    ) -> None:
        """Send an event if a command is configured, and log the attempt.

        Call this after committing: the command may be slow and must not hold the
        write lock. No failure here reaches the caller, whose own work is already done.
        """
        if not self.command.strip():
            return
        payload = json.dumps({
            "event": event,
            "timestamp": format_utc(now),
            "line_id": line_id,
            "task_id": task_id,
            "report_id": report_id,
            "parent_line_id": parent_line_id,
            "title": title,
            "summary": summary,
            "recommended_action": recommended_action,
            "reply_cmd": shlex.join(["crosscheck", "--root", str(store.root), *reply_args]),
        })
        status, exit_code = self._deliver(payload.encode("utf-8"))
        self.sent += status == "sent"
        with contextlib.suppress(sqlite3.Error), store.transaction():
            store.conn.execute(
                "INSERT INTO notifications (notification_id, event, line_id, status, exit_code,"
                " payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (new_id("notification"), event, line_id, status, exit_code, payload,
                 format_utc(now)),
            )

    def _deliver(self, data: bytes) -> tuple[str, int | None]:
        try:
            argv = shlex.split(self.command)
        except ValueError:  # unbalanced quotes
            return "failed", None
        result = run_command(argv, data, self.timeout, capture=False)
        return ("sent" if result.status == "ok" else result.status), result.exit_code


def checkin_needed(
    line_id: str, checkin_id: str, title: str, summary: str, *, task_id: str | None = None,
    report_id: str | None = None,
) -> dict:
    """The event for a halt that waits for a person, as arguments to `Notifier.send`."""
    return {
        "event": "checkin_needed", "line_id": line_id, "task_id": task_id,
        "report_id": report_id, "title": title, "summary": summary,
        "recommended_action": "Look into it, then continue the line or leave it halted.",
        "reply_args": ["checkin", "approve", checkin_id, "--action", "continue"],
    }
