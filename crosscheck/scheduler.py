"""Epic 3: Fake-clock scheduler lifecycle and concurrency-safe atomic tick engine."""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from crosscheck.clock import format_timestamp, parse_timestamp
from crosscheck.db import connect, new_id, require_line
from crosscheck.errors import CrossCheckError

VALID_CADENCES = frozenset({"daily", "weekly", "monthly"})
_AT_RE = re.compile(r"^(\d{2}):(\d{2})$")


def parse_at_time(at_time: str) -> tuple[int, int]:
    if not isinstance(at_time, str):
        raise CrossCheckError("'--at' must be a zero-padded 24-hour UTC time HH:MM.")
    m = _AT_RE.match(at_time.strip())
    if not m:
        raise CrossCheckError(f"Invalid '--at' value '{at_time}': expected zero-padded HH:MM (e.g. 09:00).")
    hour = int(m.group(1))
    minute = int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise CrossCheckError(f"Invalid '--at' time '{at_time}': hour must be 00-23, minute 00-59.")
    return hour, minute


def validate_schedule_params(
    *,
    cadence: str,
    at_time: str,
    weekday: int | None,
    day_of_month: int | None,
    pause_after: int | None = None,
) -> tuple[str, str, int | None, int | None, int]:
    if cadence not in VALID_CADENCES:
        raise CrossCheckError(f"Invalid cadence '{cadence}': must be daily, weekly, or monthly.")
    hour, minute = parse_at_time(at_time)
    clean_at = f"{hour:02d}:{minute:02d}"

    if weekday is not None:
        if isinstance(weekday, bool) or not isinstance(weekday, int) or not (0 <= weekday <= 6):
            raise CrossCheckError("'--weekday' must be an integer between 0 (Mon) and 6 (Sun).")
    if day_of_month is not None:
        if isinstance(day_of_month, bool) or not isinstance(day_of_month, int) or not (1 <= day_of_month <= 28):
            raise CrossCheckError("'--day' must be an integer between 1 and 28.")

    eff_weekday = (weekday if weekday is not None else 0) if cadence == "weekly" else weekday
    eff_day = (day_of_month if day_of_month is not None else 1) if cadence == "monthly" else day_of_month

    eff_pause_after = 3 if pause_after is None else pause_after
    if isinstance(eff_pause_after, bool) or not isinstance(eff_pause_after, int) or eff_pause_after < 1:
        raise CrossCheckError("'--pause-after' must be an integer >= 1.")

    return cadence, clean_at, eff_weekday, eff_day, eff_pause_after


def next_slot_after(
    cadence: str,
    at_time: str,
    weekday: int | None,
    day_of_month: int | None,
    after_dt: datetime,
) -> datetime:
    """Return the first UTC scheduled slot strictly greater than after_dt."""
    utc_dt = after_dt.astimezone(timezone.utc)
    hour, minute = parse_at_time(at_time)

    if cadence == "daily":
        candidate = utc_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= utc_dt:
            candidate += timedelta(days=1)
        return candidate

    if cadence == "weekly":
        target_wd = 0 if weekday is None else int(weekday)
        days_ahead = (target_wd - utc_dt.weekday()) % 7
        base = utc_dt + timedelta(days=days_ahead)
        candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= utc_dt:
            candidate += timedelta(days=7)
        return candidate

    if cadence == "monthly":
        target_day = 1 if day_of_month is None else int(day_of_month)
        candidate = datetime(
            utc_dt.year, utc_dt.month, target_day, hour, minute, 0, tzinfo=timezone.utc
        )
        if candidate <= utc_dt:
            if utc_dt.month == 12:
                year, month = utc_dt.year + 1, 1
            else:
                year, month = utc_dt.year, utc_dt.month + 1
            candidate = datetime(year, month, target_day, hour, minute, 0, tzinfo=timezone.utc)
        return candidate

    raise CrossCheckError(f"Unsupported cadence '{cadence}'.")


def _require_schedule(conn: sqlite3.Connection, schedule_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM schedules WHERE schedule_id = ?",
        (schedule_id,),
    ).fetchone()
    if row is None:
        raise CrossCheckError(f"Unknown schedule_id: '{schedule_id}'.")
    return row


def create_schedule(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    question: str,
    decision_for: str,
    cadence: str,
    at_time: str,
    now: datetime,
    weekday: int | None = None,
    day_of_month: int | None = None,
    pause_after: int | None = None,
) -> dict[str, Any]:
    require_line(conn, line_id)
    if not isinstance(question, str) or not question.strip():
        raise CrossCheckError("'--question' must be a non-empty string.")
    if not isinstance(decision_for, str) or not decision_for.strip():
        raise CrossCheckError("'--decision-for' must be a non-empty string.")

    cad, clean_at, eff_wd, eff_day, eff_pause = validate_schedule_params(
        cadence=cadence,
        at_time=at_time,
        weekday=weekday,
        day_of_month=day_of_month,
        pause_after=pause_after,
    )
    due_dt = next_slot_after(cad, clean_at, eff_wd, eff_day, now)
    due_str = format_timestamp(due_dt)
    ts = format_timestamp(now)
    schedule_id = new_id("sch")

    conn.execute(
        """
        INSERT INTO schedules (
            schedule_id, line_id, question, decision_for,
            cadence, at_time, weekday, day_of_month, pause_after,
            status, pause_reason, last_run_at, next_due_at,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_approval', NULL, NULL, ?, ?, ?)
        """,
        (
            schedule_id,
            line_id,
            question.strip(),
            decision_for.strip(),
            cad,
            clean_at,
            eff_wd,
            eff_day,
            eff_pause,
            due_str,
            ts,
            ts,
        ),
    )
    conn.commit()
    return {
        "schedule_id": schedule_id,
        "line_id": line_id,
        "status": "pending_approval",
        "next_due_at": due_str,
    }


def approve_schedule(
    conn: sqlite3.Connection,
    *,
    schedule_id: str,
    now: datetime,
) -> dict[str, Any]:
    sched = _require_schedule(conn, schedule_id)
    if sched["status"] != "pending_approval":
        raise CrossCheckError(
            f"Cannot approve schedule '{schedule_id}': status is '{sched['status']}' "
            "(must be 'pending_approval')."
        )
    due_str = format_timestamp(
        next_slot_after(
            sched["cadence"],
            sched["at_time"],
            sched["weekday"],
            sched["day_of_month"],
            now,
        )
    )
    ts = format_timestamp(now)
    conn.execute(
        """
        UPDATE schedules
        SET status = 'active', pause_reason = NULL, next_due_at = ?, updated_at = ?
        WHERE schedule_id = ?
        """,
        (due_str, ts, schedule_id),
    )
    conn.commit()
    return {
        "schedule_id": schedule_id,
        "status": "active",
        "next_due_at": due_str,
    }


def update_schedule(
    conn: sqlite3.Connection,
    *,
    schedule_id: str,
    now: datetime,
    question: str | None = None,
    cadence: str | None = None,
    at_time: str | None = None,
    weekday: int | None = None,
    day_of_month: int | None = None,
) -> dict[str, Any]:
    sched = _require_schedule(conn, schedule_id)

    new_q = sched["question"] if question is None else question.strip()
    if not new_q:
        raise CrossCheckError("'--question' must be a non-empty string.")

    new_cad = sched["cadence"] if cadence is None else cadence
    new_at = sched["at_time"] if at_time is None else at_time
    new_wd = sched["weekday"] if weekday is None else weekday
    new_day = sched["day_of_month"] if day_of_month is None else day_of_month

    cad, clean_at, eff_wd, eff_day, _ = validate_schedule_params(
        cadence=new_cad,
        at_time=new_at,
        weekday=new_wd,
        day_of_month=new_day,
        pause_after=int(sched["pause_after"]),
    )

    prior_status = sched["status"]
    approval_reset = prior_status == "active"
    due_str = format_timestamp(next_slot_after(cad, clean_at, eff_wd, eff_day, now))
    ts = format_timestamp(now)

    conn.execute(
        """
        UPDATE schedules
        SET question = ?, cadence = ?, at_time = ?, weekday = ?, day_of_month = ?,
            status = 'pending_approval', pause_reason = NULL, next_due_at = ?, updated_at = ?
        WHERE schedule_id = ?
        """,
        (new_q, cad, clean_at, eff_wd, eff_day, due_str, ts, schedule_id),
    )
    conn.commit()
    return {
        "schedule_id": schedule_id,
        "status": "pending_approval",
        "approval_reset": approval_reset,
        "next_due_at": due_str,
    }


def pause_schedule(
    conn: sqlite3.Connection,
    *,
    schedule_id: str,
    now: datetime,
    reason: str | None = None,
) -> dict[str, Any]:
    sched = _require_schedule(conn, schedule_id)
    if sched["status"] != "active":
        raise CrossCheckError(
            f"Cannot pause schedule '{schedule_id}': status is '{sched['status']}' (must be 'active')."
        )
    pause_reason = (reason.strip() if isinstance(reason, str) and reason.strip() else "manual")
    ts = format_timestamp(now)
    conn.execute(
        """
        UPDATE schedules
        SET status = 'paused', pause_reason = ?, updated_at = ?
        WHERE schedule_id = ?
        """,
        (pause_reason, ts, schedule_id),
    )
    conn.commit()
    return {
        "schedule_id": schedule_id,
        "status": "paused",
        "pause_reason": pause_reason,
    }


def resume_schedule(
    conn: sqlite3.Connection,
    *,
    schedule_id: str,
    now: datetime,
) -> dict[str, Any]:
    sched = _require_schedule(conn, schedule_id)
    if sched["status"] != "paused":
        raise CrossCheckError(
            f"Cannot resume schedule '{schedule_id}': status is '{sched['status']}' (must be 'paused')."
        )
    due_str = format_timestamp(
        next_slot_after(
            sched["cadence"],
            sched["at_time"],
            sched["weekday"],
            sched["day_of_month"],
            now,
        )
    )
    ts = format_timestamp(now)
    conn.execute(
        """
        UPDATE schedules
        SET status = 'active', pause_reason = NULL, next_due_at = ?, updated_at = ?
        WHERE schedule_id = ?
        """,
        (due_str, ts, schedule_id),
    )
    conn.commit()
    return {
        "schedule_id": schedule_id,
        "status": "active",
        "next_due_at": due_str,
    }


def list_schedules(conn: sqlite3.Connection, *, line_id: str | None = None) -> dict[str, Any]:
    if line_id is not None:
        require_line(conn, line_id)
        rows = conn.execute(
            "SELECT * FROM schedules WHERE line_id = ? ORDER BY seq ASC",
            (line_id,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM schedules ORDER BY seq ASC").fetchall()
    return {
        "schedules": [
            {
                "schedule_id": r["schedule_id"],
                "line_id": r["line_id"],
                "question": r["question"],
                "cadence": r["cadence"],
                "at": r["at_time"],
                "status": r["status"],
                "pause_reason": r["pause_reason"],
                "last_run_at": r["last_run_at"],
                "next_due_at": r["next_due_at"],
            }
            for r in rows
        ]
    }


def pause_active_schedules_for_line(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    now: datetime,
    reason: str = "line_paused_or_limit",
) -> None:
    """Pause all currently active schedules for a line (does not commit)."""
    ts = format_timestamp(now)
    conn.execute(
        """
        UPDATE schedules
        SET status = 'paused', pause_reason = ?, updated_at = ?
        WHERE line_id = ? AND status = 'active'
        """,
        (reason, ts, line_id),
    )


def resume_schedules_for_line_by_reason(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    now: datetime,
    reason: str = "line_paused_or_limit",
) -> None:
    """Resume paused schedules matching pause_reason, recomputing next_due_at > now (does not commit)."""
    ts = format_timestamp(now)
    rows = conn.execute(
        """
        SELECT * FROM schedules
        WHERE line_id = ? AND status = 'paused' AND pause_reason = ?
        ORDER BY seq ASC
        """,
        (line_id, reason),
    ).fetchall()
    for sched in rows:
        due_str = format_timestamp(
            next_slot_after(
                sched["cadence"],
                sched["at_time"],
                sched["weekday"],
                sched["day_of_month"],
                now,
            )
        )
        conn.execute(
            """
            UPDATE schedules
            SET status = 'active', pause_reason = NULL, next_due_at = ?, updated_at = ?
            WHERE schedule_id = ?
            """,
            (due_str, ts, sched["schedule_id"]),
        )


def run_tick(root: Path, *, now: datetime) -> dict[str, Any]:
    """Run atomic BEGIN IMMEDIATE tick across all active schedules on open lines."""
    ts = format_timestamp(now)
    created_tasks: list[dict[str, Any]] = []
    skipped_open: list[dict[str, Any]] = []

    conn = connect(root, must_exist=True, isolation_level=None)
    try:
        # Acquire write lock immediately; retry briefly if busy_timeout triggers under extreme contention.
        for attempt in range(5):
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() and attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise CrossCheckError(f"Database busy during tick: {exc}") from exc

        try:
            sched_rows = conn.execute(
                """
                SELECT s.*
                FROM schedules s
                JOIN lines l ON s.line_id = l.line_id
                WHERE s.status = 'active' AND l.status = 'open'
                ORDER BY s.seq ASC
                """
            ).fetchall()

            for s in sched_rows:
                oldest_due = parse_timestamp(s["next_due_at"])
                if now < oldest_due:
                    continue

                open_task = conn.execute(
                    """
                    SELECT task_id FROM tasks
                    WHERE schedule_id = ? AND status = 'open'
                    ORDER BY seq ASC LIMIT 1
                    """,
                    (s["schedule_id"],),
                ).fetchone()

                if open_task is not None:
                    new_due = next_slot_after(
                        s["cadence"], s["at_time"], s["weekday"], s["day_of_month"], now
                    )
                    conn.execute(
                        "UPDATE schedules SET next_due_at = ?, updated_at = ? WHERE schedule_id = ?",
                        (format_timestamp(new_due), ts, s["schedule_id"]),
                    )
                    skipped_open.append(
                        {
                            "schedule_id": s["schedule_id"],
                            "open_task_id": open_task["task_id"],
                        }
                    )
                else:
                    slots_covered = 0
                    slot = oldest_due
                    while slot <= now:
                        slots_covered += 1
                        slot = next_slot_after(
                            s["cadence"], s["at_time"], s["weekday"], s["day_of_month"], slot
                        )
                    new_due = slot
                    late = (slots_covered > 1) or ((now - oldest_due).total_seconds() > 60)

                    task_id = new_id("task")
                    conn.execute(
                        """
                        INSERT INTO tasks (
                            task_id, line_id, question, decision_for, author,
                            status, scheduled, schedule_id, late, created_at
                        ) VALUES (?, ?, ?, ?, NULL, 'open', 1, ?, ?, ?)
                        """,
                        (
                            task_id,
                            s["line_id"],
                            s["question"],
                            s["decision_for"],
                            s["schedule_id"],
                            1 if late else 0,
                            ts,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE schedules
                        SET last_run_at = ?, next_due_at = ?, updated_at = ?
                        WHERE schedule_id = ?
                        """,
                        (ts, format_timestamp(new_due), ts, s["schedule_id"]),
                    )
                    created_tasks.append(
                        {
                            "task_id": task_id,
                            "schedule_id": s["schedule_id"],
                            "late": late,
                            "slots_covered": slots_covered,
                        }
                    )

            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()

    return {
        "now": ts,
        "created_tasks": created_tasks,
        "skipped_open": skipped_open,
        "auto_paused": [],
    }
