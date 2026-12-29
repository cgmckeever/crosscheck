"""Black-box subprocess runner and the notify_cmd adapter."""

import json
import os
import shlex
import signal
import sqlite3
import subprocess


def run_command(argv, payload, timeout, capture):
    """Run argv in its own session with JSON on stdin.

    Returns (exit_code, stdout bytes). Raises subprocess.TimeoutExpired after killing the
    whole process group, or OSError when the command cannot start.
    """
    process = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        stdout, _ = process.communicate(json.dumps(payload).encode("utf-8"), timeout=timeout)
        return process.returncode, stdout
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.communicate(timeout=1)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            for pipe in (process.stdin, process.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        raise


def queue(app, event, line_id, title, summary, action, task_id=None, report_id=None, parent=None, reply=None):
    """Queue one notification; the surrounding transaction delivers it after commit.

    reply is an optional (checkin_id, suggested action) pair.
    """
    reply_cmd = None
    if reply:
        reply_cmd = f"crosscheck --root {shlex.quote(str(app.root))} checkin approve {reply[0]} --action {reply[1]}"
    app.queue_event(
        {
            "event": event,
            "timestamp": app.stamp(),
            "line_id": line_id,
            "task_id": task_id,
            "report_id": report_id,
            "parent_line_id": parent,
            "title": title,
            "summary": summary,
            "recommended_action": action,
            "reply_cmd": reply_cmd,
        }
    )


def deliver(app, event):
    """Send one event and log the attempt. Never raises for a broken notifier."""
    status, exit_code, error = "failed", None, None
    try:
        argv = shlex.split(app.notify_cmd)
        exit_code, _ = run_command(argv, event, app.notify_timeout, capture=False)
        status = "sent" if exit_code == 0 else "failed"
    except subprocess.TimeoutExpired:
        status, error = "timeout", f"no exit within {app.notify_timeout:g}s"
    except (OSError, ValueError, IndexError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    if status == "sent":
        app.notifications_sent += 1
    try:
        app.insert(
            "notifications",
            event=event["event"],
            line_id=event["line_id"],
            payload=json.dumps(event),
            status=status,
            exit_code=exit_code,
            error=error,
            created_at=app.stamp(),
        )
    except sqlite3.Error:
        pass  # the state change is already committed; a lost log row must not undo it
