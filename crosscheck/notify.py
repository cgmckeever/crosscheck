"""Best-effort alerts: one JSON event piped to an operator-supplied command."""

import contextlib
import json
import os
import shlex
import signal
import sqlite3
import subprocess
from datetime import datetime

from .clock import format_utc
from .store import Store, new_id

TIMEOUT_SECONDS = 5.0


def notify(
    store: Store, now: datetime, *, event: str, line_id: str, title: str, summary: str,
    recommended_action: str, reply_args: list[str], task_id: str | None = None,
    report_id: str | None = None, parent_line_id: str | None = None,
) -> None:
    """Send an event if CROSSCHECK_NOTIFY_CMD is set, and log the attempt.

    Call this after committing: the command may be slow and must not hold the write
    lock. No failure here reaches the caller, whose own work is already done.
    """
    command = os.environ.get("CROSSCHECK_NOTIFY_CMD", "")
    if not command.strip():
        return
    payload = {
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
    }
    status, exit_code = _deliver(command, json.dumps(payload).encode("utf-8"))
    with contextlib.suppress(sqlite3.Error), store.transaction():
        store.conn.execute(
            "INSERT INTO notifications (notification_id, event, line_id, status, exit_code,"
            " payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (new_id("notification"), event, line_id, status, exit_code, json.dumps(payload),
             format_utc(now)),
        )


def _deliver(command: str, data: bytes) -> tuple[str, int | None]:
    """Run the command in its own process group; return (status, exit code)."""
    try:
        process = subprocess.Popen(
            shlex.split(command), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except (OSError, ValueError, IndexError):  # missing program, bad quoting, only a comment
        return "failed", None
    try:
        process.communicate(data, timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        return "timeout", None
    return ("sent" if process.returncode == 0 else "failed"), process.returncode
