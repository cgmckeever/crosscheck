"""Recurring questions and the idempotent tick engine (E3)."""

import datetime as dt
import re

from .research import add_task
from .util import Refusal, is_count, iso, new_id, nonblank, parse_time

LINE_PAUSE = "line_paused_or_limit"


# -- slot arithmetic ---------------------------------------------------------------
def next_slot(spec, after):
    """First matching UTC slot strictly later than `after`. spec has cadence, at, weekday, day."""
    hour, minute = map(int, spec["at"].split(":"))
    slot = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if spec["cadence"] == "daily":
        return slot if slot > after else slot + dt.timedelta(days=1)
    if spec["cadence"] == "weekly":
        slot += dt.timedelta(days=(spec["weekday"] - slot.weekday()) % 7)
        return slot if slot > after else slot + dt.timedelta(days=7)
    slot = slot.replace(day=spec["day"])
    if slot > after:
        return slot
    return slot.replace(year=slot.year + slot.month // 12, month=slot.month % 12 + 1)


def _check_spec(cadence, at, weekday, day):
    if cadence not in ("daily", "weekly", "monthly"):
        raise Refusal("--cadence must be daily, weekly or monthly")
    if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", at or ""):
        raise Refusal("--at must be a zero-padded 24h time as HH:MM")
    if weekday is not None and cadence != "weekly":
        raise Refusal("--weekday only applies to a weekly schedule")
    if day is not None and cadence != "monthly":
        raise Refusal("--day only applies to a monthly schedule")
    if weekday is not None and not 0 <= weekday <= 6:
        raise Refusal("--weekday must be 0 (Monday) to 6 (Sunday)")
    if day is not None and not 1 <= day <= 28:
        raise Refusal("--day must be 1 to 28")
    if cadence == "weekly" and weekday is None:
        weekday = 0
    if cadence == "monthly" and day is None:
        day = 1
    return {"cadence": cadence, "at": at, "weekday": weekday, "day": day}


# -- lifecycle ---------------------------------------------------------------------
def create(app, line_id, question, decision_for, cadence, at, weekday=None, day=None, pause_after=3):
    question, decision_for = nonblank(question, "--question"), nonblank(decision_for, "--decision-for")
    spec = _check_spec(cadence, at, weekday, day)
    if not is_count(pause_after, 1):
        raise Refusal("--pause-after must be at least 1")
    due = iso(next_slot(spec, app.now()))
    schedule_id = new_id("sch")
    with app.tx():
        line = app.line(line_id)
        if line["status"] in ("closed", "stopped"):
            raise Refusal(f"line {line_id} is {line['status']}")
        app.insert(
            "schedules",
            schedule_id=schedule_id,
            line_id=line_id,
            question=question,
            decision_for=decision_for,
            pause_after=pause_after,
            status="pending_approval",
            next_due_at=due,
            created_at=app.stamp(),
            **spec,
        )
    return {"schedule_id": schedule_id, "line_id": line_id, "status": "pending_approval", "next_due_at": due}


def activate(app, schedule):
    """Make a schedule active from now on; slots missed while it was inactive never accrue."""
    due = iso(next_slot(schedule, app.now()))
    app.conn.execute(
        "UPDATE schedules SET status = 'active', pause_reason = NULL, next_due_at = ? WHERE schedule_id = ?",
        (due, schedule["schedule_id"]),
    )
    return due


def _expect(schedule, status):
    if schedule["status"] != status:
        raise Refusal(f"schedule {schedule['schedule_id']} is {schedule['status']}, not {status}")


def _start(app, schedule_id, from_status):
    with app.tx():
        schedule = app.schedule(schedule_id)
        _expect(schedule, from_status)
        due = activate(app, schedule)
    return {"schedule_id": schedule_id, "status": "active", "next_due_at": due}


def approve(app, schedule_id):
    return _start(app, schedule_id, "pending_approval")


def resume(app, schedule_id):
    return _start(app, schedule_id, "paused")


def update(app, schedule_id, question=None, cadence=None, at=None, weekday=None, day=None):
    if all(value is None for value in (question, cadence, at, weekday, day)):
        raise Refusal("nothing to update: pass at least one field")
    with app.tx():
        old = app.schedule(schedule_id)
        question = old["question"] if question is None else nonblank(question, "--question")
        cadence = cadence or old["cadence"]
        if cadence == old["cadence"]:
            weekday = old["weekday"] if weekday is None else weekday
            day = old["day"] if day is None else day
        spec = _check_spec(cadence, old["at"] if at is None else at, weekday, day)
        due = iso(next_slot(spec, app.now()))
        app.conn.execute(
            "UPDATE schedules SET question = ?, cadence = ?, at = ?, weekday = ?, day = ?, next_due_at = ?,"
            " status = 'pending_approval', pause_reason = NULL WHERE schedule_id = ?",
            (question, *spec.values(), due, schedule_id),
        )
    return {
        "schedule_id": schedule_id,
        "status": "pending_approval",
        "approval_reset": old["status"] == "active",
        "next_due_at": due,
    }


def set_paused(app, schedule_id, reason):
    app.conn.execute(
        "UPDATE schedules SET status = 'paused', pause_reason = ? WHERE schedule_id = ?", (reason, schedule_id)
    )


def pause(app, schedule_id, reason="manual"):
    reason = nonblank(reason, "--reason")
    with app.tx():
        _expect(app.schedule(schedule_id), "active")
        set_paused(app, schedule_id, reason)
    return {"schedule_id": schedule_id, "status": "paused", "pause_reason": reason}


def pause_line(app, line_id):
    app.conn.execute(
        "UPDATE schedules SET status = 'paused', pause_reason = ? WHERE line_id = ? AND status = 'active'",
        (LINE_PAUSE, line_id),
    )


def resume_line(app, line_id):
    for schedule in app.all(
        "SELECT * FROM schedules WHERE line_id = ? AND status = 'paused' AND pause_reason = ?", line_id, LINE_PAUSE
    ):
        activate(app, schedule)


def list_all(app, line_id=None):
    keys = (
        "schedule_id",
        "line_id",
        "question",
        "cadence",
        "at",
        "status",
        "pause_reason",
        "last_run_at",
        "next_due_at",
    )
    if line_id is None:
        rows = app.all("SELECT * FROM schedules ORDER BY seq")
    else:
        app.line(line_id)
        rows = app.all("SELECT * FROM schedules WHERE line_id = ? ORDER BY seq", line_id)
    return {"schedules": [{key: row[key] for key in keys} for row in rows]}


# -- tick --------------------------------------------------------------------------
def tick(app):
    created, skipped = [], []
    now = app.now()
    # BEGIN IMMEDIATE serializes concurrent ticks: the loser sees next_due_at already advanced.
    with app.tx():
        for schedule in app.all(
            "SELECT s.* FROM schedules s JOIN lines l ON l.line_id = s.line_id"
            " WHERE s.status = 'active' AND l.status = 'open' ORDER BY s.seq"
        ):
            oldest = parse_time(schedule["next_due_at"])
            if now < oldest:
                continue
            slots, upcoming = 0, oldest
            while upcoming <= now:
                slots += 1
                upcoming = next_slot(schedule, upcoming)
            schedule_id = schedule["schedule_id"]
            open_task = app.value(
                "SELECT task_id FROM tasks WHERE schedule_id = ? AND status = 'open' ORDER BY seq LIMIT 1", schedule_id
            )
            if open_task:
                skipped.append({"schedule_id": schedule_id, "open_task_id": open_task})
                last_run = schedule["last_run_at"]
            else:
                late = slots > 1 or (now - oldest).total_seconds() > 60
                task_id = add_task(
                    app,
                    schedule["line_id"],
                    schedule["question"],
                    schedule["decision_for"],
                    schedule_id=schedule_id,
                    late=late,
                )
                created.append({"task_id": task_id, "schedule_id": schedule_id, "late": late, "slots_covered": slots})
                last_run = iso(now)
            app.conn.execute(
                "UPDATE schedules SET next_due_at = ?, last_run_at = ? WHERE schedule_id = ?",
                (iso(upcoming), last_run, schedule_id),
            )
    return {"now": iso(now), "created_tasks": created, "skipped_open": skipped, "auto_paused": []}
