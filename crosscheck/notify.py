"""Black-box notification adapter runner with timeout, process-group kill, and SQLite audit log."""

from __future__ import annotations

import json
import os
import shlex
import signal
import sqlite3
import subprocess
from datetime import datetime
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import new_id

DEFAULT_NOTIFY_TIMEOUT = 5.0


def resolve_notify_cmd(cli_notify_cmd: str | None = None) -> str | None:
    cmd = cli_notify_cmd if cli_notify_cmd is not None else os.environ.get("CROSSCHECK_NOTIFY_CMD")
    if cmd is None or not cmd.strip():
        return None
    return cmd.strip()


def send_notification(
    conn: sqlite3.Connection,
    *,
    event: str,
    now: datetime,
    line_id: str | None,
    title: str,
    summary: str,
    recommended_action: str,
    reply_cmd: str,
    task_id: str | None = None,
    report_id: str | None = None,
    parent_line_id: str | None = None,
    notify_cmd: str | None = None,
    notify_timeout: float = DEFAULT_NOTIFY_TIMEOUT,
) -> bool:
    """Invoke notify_cmd if configured, log attempt in SQLite, and return True iff sent."""
    cmd_str = resolve_notify_cmd(notify_cmd)
    if not cmd_str:
        return False

    ts = format_timestamp(now)
    payload: dict[str, Any] = {
        "event": event,
        "timestamp": ts,
        "line_id": line_id,
        "task_id": task_id,
        "report_id": report_id,
        "parent_line_id": parent_line_id,
        "title": title,
        "summary": summary,
        "recommended_action": recommended_action,
        "reply_cmd": reply_cmd,
    }
    payload_str = json.dumps(payload, sort_keys=True)

    status = "failed"
    exit_code: int | None = None
    try:
        argv = shlex.split(cmd_str)
        if not argv:
            raise ValueError("Empty notify command")
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
            start_new_session=True,
        )
        try:
            proc.communicate(input=payload_str.encode("utf-8"), timeout=float(notify_timeout))
            exit_code = proc.returncode
            status = "sent" if exit_code == 0 else "failed"
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.communicate(timeout=1.0)
            except Exception:
                pass
            status = "timeout"
            exit_code = None
    except Exception:
        status = "failed"
        exit_code = None

    notif_id = new_id("ntf")
    try:
        conn.execute(
            """
            INSERT INTO notifications (
                notification_id, event, line_id, task_id, report_id,
                parent_line_id, payload_json, status, exit_code, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                notif_id,
                event,
                line_id,
                task_id,
                report_id,
                parent_line_id,
                payload_str,
                status,
                exit_code,
                ts,
            ),
        )
        conn.commit()
    except Exception:
        # Notifications must never crash or block callers.
        pass

    return status == "sent"
