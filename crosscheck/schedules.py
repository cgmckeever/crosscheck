"""Recurring questions: slot arithmetic, the approval lifecycle and `tick`."""

import sqlite3
from datetime import datetime, timedelta

from .clock import format_utc, parse_now
from .commands import require_text
from .errors import CrossCheckError
from .store import Store, new_id

DEFAULT_WEEKDAY = 0
DEFAULT_DAY = 1
LATE_AFTER = timedelta(seconds=60)


def next_slot(after: datetime, *, cadence: str, at: str, weekday: int, day: int) -> datetime:
    """Return the first matching UTC slot strictly later than `after`."""
    hour, minute = map(int, at.split(":"))
    slot = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cadence == "monthly":
        slot = slot.replace(day=day)
        if slot <= after:
            # Days stop at 28, so 32 days past any slot is always next month.
            slot = (slot.replace(day=1) + timedelta(days=32)).replace(day=day)
        return slot
    period = timedelta(days=1)
    if cadence == "weekly":
        period = timedelta(days=7)
        slot += timedelta(days=weekday - slot.weekday())
    return slot if slot > after else slot + period


def slot_after(after: datetime, schedule: sqlite3.Row) -> datetime:
    return next_slot(after, cadence=schedule["cadence"], at=schedule["at"],
                     weekday=schedule["weekday"], day=schedule["day"])


def _get(store: Store, schedule_id: str, required_status: str | None = None) -> sqlite3.Row:
    row = store.conn.execute(
        "SELECT * FROM schedules WHERE schedule_id = ?", (schedule_id,)
    ).fetchone()
    if row is None:
        raise CrossCheckError(f"unknown schedule: {schedule_id}")
    if required_status and row["status"] != required_status:
        raise CrossCheckError(
            f"schedule {schedule_id} is {row['status']}, not {required_status}"
        )
    return row


def _slot_fields(cadence: str, weekday: int | None, day: int | None) -> tuple[int, int]:
    """Apply defaults, refusing a day option the cadence would ignore."""
    if weekday is not None and cadence != "weekly":
        raise CrossCheckError(f"--weekday applies to weekly schedules, not {cadence}")
    if day is not None and cadence != "monthly":
        raise CrossCheckError(f"--day applies to monthly schedules, not {cadence}")
    return (DEFAULT_WEEKDAY if weekday is None else weekday,
            DEFAULT_DAY if day is None else day)


def schedule_create(
    store: Store, now: datetime, *, line_id: str, question: str, decision_for: str,
    cadence: str, at: str, weekday: int | None, day: int | None, pause_after: int,
) -> dict:
    require_text(question, "--question")
    require_text(decision_for, "--decision-for")
    weekday, day = _slot_fields(cadence, weekday, day)
    due = format_utc(next_slot(now, cadence=cadence, at=at, weekday=weekday, day=day))
    schedule_id = new_id("schedule")
    with store.transaction():
        store.require_open_line(line_id)
        store.conn.execute(
            "INSERT INTO schedules (schedule_id, line_id, question, decision_for, cadence, at,"
            " weekday, day, pause_after, status, next_due_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_approval', ?, ?)",
            (schedule_id, line_id, question, decision_for, cadence, at, weekday, day,
             pause_after, due, format_utc(now)),
        )
    return {"schedule_id": schedule_id, "line_id": line_id, "status": "pending_approval",
            "next_due_at": due}


def schedule_update(
    store: Store, now: datetime, *, schedule_id: str, question: str | None,
    cadence: str | None, at: str | None, weekday: int | None, day: int | None,
) -> dict:
    """Change a schedule. Whatever its status was, it needs approval again."""
    if all(value is None for value in (question, cadence, at, weekday, day)):
        raise CrossCheckError("nothing to update: pass at least one option")
    if question is not None:
        require_text(question, "--question")
    with store.transaction():
        row = _get(store, schedule_id)
        cadence = cadence or row["cadence"]
        at = at or row["at"]
        if cadence == row["cadence"]:
            # Keep the stored day, but only the one this cadence uses.
            if cadence == "weekly" and weekday is None:
                weekday = row["weekday"]
            if cadence == "monthly" and day is None:
                day = row["day"]
        weekday, day = _slot_fields(cadence, weekday, day)
        due = format_utc(next_slot(now, cadence=cadence, at=at, weekday=weekday, day=day))
        store.conn.execute(
            "UPDATE schedules SET question = ?, cadence = ?, at = ?, weekday = ?, day = ?,"
            " status = 'pending_approval', pause_reason = NULL, next_due_at = ?"
            " WHERE schedule_id = ?",
            (row["question"] if question is None else question, cadence, at, weekday, day, due,
             schedule_id),
        )
    return {"schedule_id": schedule_id, "status": "pending_approval",
            "approval_reset": row["status"] == "active", "next_due_at": due}


def activate(store: Store, now: datetime, schedule: sqlite3.Row) -> str:
    """Start a schedule from its next future slot; the caller holds the transaction."""
    due = format_utc(slot_after(now, schedule))
    store.conn.execute(
        "UPDATE schedules SET status = 'active', pause_reason = NULL, next_due_at = ?"
        " WHERE schedule_id = ?",
        (due, schedule["schedule_id"]),
    )
    return due


def schedule_approve(store: Store, now: datetime, schedule_id: str) -> dict:
    return _activate_from(store, now, schedule_id, "pending_approval")


def schedule_resume(store: Store, now: datetime, schedule_id: str) -> dict:
    return _activate_from(store, now, schedule_id, "paused")


def _activate_from(store: Store, now: datetime, schedule_id: str, required: str) -> dict:
    with store.transaction():
        due = activate(store, now, _get(store, schedule_id, required))
    return {"schedule_id": schedule_id, "status": "active", "next_due_at": due}


def pause(store: Store, schedule_id: str, reason: str) -> None:
    """Pause a schedule; the caller holds the transaction and has checked its status."""
    store.conn.execute(
        "UPDATE schedules SET status = 'paused', pause_reason = ? WHERE schedule_id = ?",
        (reason, schedule_id),
    )


def schedule_pause(store: Store, schedule_id: str, reason: str) -> dict:
    require_text(reason, "--reason")
    with store.transaction():
        _get(store, schedule_id, "active")
        pause(store, schedule_id, reason)
    return {"schedule_id": schedule_id, "status": "paused", "pause_reason": reason}


def schedule_list(store: Store, line_id: str | None) -> dict:
    if line_id is not None:
        store.get_line(line_id)
    rows = store.conn.execute(
        "SELECT schedule_id, line_id, question, cadence, at, status, pause_reason,"
        " last_run_at, next_due_at FROM schedules"
        " WHERE line_id = coalesce(?, line_id) ORDER BY seq",
        (line_id,),
    )
    return {"schedules": [dict(row) for row in rows]}


def tick(store: Store, now: datetime) -> dict:
    """Create at most one task for each due schedule.

    Due schedules are read under the write lock and moved past `now` before it is
    released, so a simultaneous tick finds nothing left to do.
    """
    created, skipped = [], []
    now_text = format_utc(now)
    with store.transaction():
        # Stored timestamps share one fixed-width format, so text order is time order.
        due_schedules = store.conn.execute(
            "SELECT schedules.* FROM schedules JOIN lines USING (line_id)"
            " WHERE schedules.status = 'active' AND lines.status = 'open'"
            " AND next_due_at <= ? ORDER BY schedules.seq", (now_text,)
        ).fetchall()
        for schedule in due_schedules:
            schedule_id = schedule["schedule_id"]
            open_task = store.conn.execute(
                "SELECT task_id FROM tasks WHERE schedule_id = ? AND status = 'open'"
                " ORDER BY seq LIMIT 1", (schedule_id,)
            ).fetchone()
            if open_task:
                skipped.append({"schedule_id": schedule_id, "open_task_id": open_task["task_id"]})
            else:
                created.append(_fire(store, now, schedule))
            store.conn.execute(
                "UPDATE schedules SET next_due_at = ?, last_run_at = ? WHERE schedule_id = ?",
                (format_utc(slot_after(now, schedule)),
                 schedule["last_run_at"] if open_task else now_text, schedule_id),
            )
    return {"now": now_text, "created_tasks": created, "skipped_open": skipped,
            "auto_paused": []}


def _fire(store: Store, now: datetime, schedule: sqlite3.Row) -> dict:
    """Create one task covering every slot from the oldest due one up to `now`."""
    oldest = parse_now(schedule["next_due_at"])
    slots, slot = 1, slot_after(oldest, schedule)
    while slot <= now:
        slots, slot = slots + 1, slot_after(slot, schedule)
    late = slots > 1 or now - oldest > LATE_AFTER
    task_id = new_id("task")
    store.conn.execute(
        "INSERT INTO tasks (task_id, line_id, question, decision_for, status, scheduled,"
        " schedule_id, late, created_at) VALUES (?, ?, ?, ?, 'open', 1, ?, ?, ?)",
        (task_id, schedule["line_id"], schedule["question"], schedule["decision_for"],
         schedule["schedule_id"], late, format_utc(now)),
    )
    return {"task_id": task_id, "schedule_id": schedule["schedule_id"], "late": late,
            "slots_covered": slots}
