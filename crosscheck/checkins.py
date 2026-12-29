"""Check-ins: items waiting for a person, and what resolving them does."""

import sqlite3
from datetime import datetime

from .clock import format_utc
from .errors import CrossCheckError
from .schedules import activate, pause
from .store import Store, new_id

# Kinds opened when a line is halted; `continue` lifts the halt.
HALT_KINDS = ("limit_rounds", "limit_tokens", "empty_rounds", "escalation", "worker_failed")
LINE_PAUSED = "line_paused_or_limit"
UNANSWERED = "unanswered_decisions"


def open_checkin(
    store: Store, now: datetime, *, line_id: str, kind: str, title: str, summary: str,
    task_id: str | None = None, report_id: str | None = None, schedule_id: str | None = None,
) -> str:
    """Insert an open check-in; the caller holds the transaction."""
    checkin_id = new_id("checkin")
    store.conn.execute(
        "INSERT INTO checkins (checkin_id, line_id, task_id, report_id, schedule_id, kind,"
        " status, title, summary, created_at) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)",
        (checkin_id, line_id, task_id, report_id, schedule_id, kind, title, summary,
         format_utc(now)),
    )
    return checkin_id


def halt_line(
    store: Store, now: datetime, *, line_id: str, line_status: str, kind: str, title: str,
    summary: str, task_id: str | None = None, report_id: str | None = None,
) -> str:
    """Pause or stop a line and its active schedules, and open a check-in saying why.

    The caller holds the transaction.
    """
    store.conn.execute("UPDATE lines SET status = ? WHERE line_id = ?", (line_status, line_id))
    store.conn.execute(
        "UPDATE schedules SET status = 'paused', pause_reason = ?"
        " WHERE line_id = ? AND status = 'active'", (LINE_PAUSED, line_id)
    )
    return open_checkin(
        store, now, line_id=line_id, kind=kind, title=title, summary=summary,
        task_id=task_id, report_id=report_id,
    )


def checkin_list(store: Store, line_id: str | None, status: str | None) -> dict:
    if line_id is not None:
        store.get_line(line_id)
    rows = store.conn.execute(
        "SELECT checkin_id, line_id, task_id, report_id, schedule_id, kind, status, title,"
        " summary, action, note FROM checkins"
        " WHERE line_id = coalesce(?, line_id) AND status = coalesce(?, status) ORDER BY seq",
        (line_id, status),
    )
    return {"checkins": [dict(row) for row in rows]}


def checkin_approve(
    store: Store, now: datetime, *, checkin_id: str, action: str, note: str | None,
) -> dict:
    with store.transaction():
        checkin = store.conn.execute(
            "SELECT * FROM checkins WHERE checkin_id = ?", (checkin_id,)
        ).fetchone()
        if checkin is None:
            raise CrossCheckError(f"unknown check-in: {checkin_id}")
        if checkin["status"] != "open":
            raise CrossCheckError(f"check-in {checkin_id} is already resolved")
        store.conn.execute(
            "UPDATE checkins SET status = 'resolved', action = ?, note = ?, resolved_at = ?"
            " WHERE checkin_id = ?",
            (action, note, format_utc(now), checkin_id),
        )
        _apply(store, now, checkin, action)
        line_status = store.get_line(checkin["line_id"])["status"]
    return {
        "checkin_id": checkin_id,
        "line_id": checkin["line_id"],
        "status": "resolved",
        "action": action,
        "line_status": line_status,
    }


def _apply(store: Store, now: datetime, checkin: sqlite3.Row, action: str) -> None:
    """Side effects by (kind, action). Pairs not listed here have none."""
    kind, line_id = checkin["kind"], checkin["line_id"]
    if kind in HALT_KINDS and action == "continue":
        store.conn.execute("UPDATE lines SET status = 'open' WHERE line_id = ?", (line_id,))
        store.conn.execute(
            "UPDATE charters SET rounds_since_checkin = 0, output_tokens_since_checkin = 0,"
            " empty_rounds_streak = 0, token_limit_tripped = 0 WHERE line_id = ?", (line_id,)
        )
        _resume_schedules(store, now, "line_id", line_id, LINE_PAUSED)
    elif kind == UNANSWERED and action == "continue":
        _resume_schedules(store, now, "schedule_id", checkin["schedule_id"], UNANSWERED)
    elif kind == "fork_approval" and action in ("approve", "drop"):
        store.conn.execute(
            "UPDATE lines SET status = ? WHERE line_id = ? AND status = 'pending_approval'",
            ("open" if action == "approve" else "stopped", line_id),
        )


def _resume_schedules(
    store: Store, now: datetime, column: str, value: str, pause_reason: str,
) -> None:
    """Reactivate schedules paused for this reason; slots missed meanwhile are dropped."""
    rows = store.conn.execute(
        f"SELECT * FROM schedules WHERE {column} = ? AND status = 'paused' AND pause_reason = ?",
        (value, pause_reason),
    ).fetchall()
    for row in rows:
        activate(store, now, row)


def pause_if_unanswered(
    store: Store, now: datetime, *, schedule_id: str, task_id: str, report_id: str,
) -> dict | None:
    """Pause an active schedule whose latest reports all await a decision.

    Counts back from its newest approved report to the first one without an open
    `decision` check-in. Returns the check-in it opened, or None. The caller holds
    the transaction.
    """
    schedule = store.conn.execute(
        "SELECT * FROM schedules WHERE schedule_id = ?", (schedule_id,)
    ).fetchone()
    if schedule["status"] != "active":
        return None
    latest = store.conn.execute(
        "SELECT EXISTS (SELECT 1 FROM checkins WHERE checkins.report_id = reports.report_id"
        " AND kind = 'decision' AND checkins.status = 'open') AS unanswered"
        " FROM reports JOIN tasks USING (task_id)"
        " WHERE schedule_id = ? AND reports.status = 'approved'"
        " ORDER BY reports.seq DESC LIMIT ?",
        (schedule_id, schedule["pause_after"]),
    ).fetchall()
    if len(latest) < schedule["pause_after"] or not all(row["unanswered"] for row in latest):
        return None
    pause(store, schedule_id, UNANSWERED)
    title = f"Schedule paused: {schedule['question']}"
    summary = f"The last {len(latest)} scheduled reports each await a decision."
    checkin_id = open_checkin(
        store, now, line_id=schedule["line_id"], kind=UNANSWERED, title=title, summary=summary,
        task_id=task_id, report_id=report_id, schedule_id=schedule_id,
    )
    return {"checkin_id": checkin_id, "title": title, "summary": summary}
