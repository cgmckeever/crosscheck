"""Recurring questions and the idempotent tick engine (no daemon)."""

import re
from datetime import timedelta

from . import validate as v
from .lines import insert_task
from .store import iso, new_id, parse_time
from .validate import Refusal

CADENCES = ("daily", "weekly", "monthly")
LINE_PAUSED = "line_paused_or_limit"
UNANSWERED = "unanswered_decisions"
LATE_AFTER = timedelta(seconds=60)


# -- slot arithmetic -----------------------------------------------------
def next_slot(sched, after):
    """First matching UTC slot strictly greater than `after`."""
    hour, minute = map(int, sched["at"].split(":"))
    slot = after.replace(hour=hour, minute=minute, second=0)
    if sched["cadence"] == "monthly":
        slot = slot.replace(day=sched["day"])
        if slot <= after:
            slot = (slot.replace(day=1) + timedelta(days=32)).replace(day=sched["day"])
        return slot
    step = 1
    if sched["cadence"] == "weekly":
        step = 7
        slot += timedelta(days=(sched["weekday"] - slot.weekday()) % 7)
    return slot if slot > after else slot + timedelta(days=step)


def count_slots(sched, first, now):
    """Number of slots in [first, now], given that `first` is a slot <= now."""
    if sched["cadence"] == "monthly":
        months = (now.year - first.year) * 12 + now.month - first.month
        this_month = first.replace(year=now.year, month=now.month)
        return months + (this_month <= now)
    return (now - first) // timedelta(days=7 if sched["cadence"] == "weekly" else 1) + 1


# -- state changes shared with check-ins and brakes ----------------------
def activate(store, sched):
    """Make a schedule active. Slots missed meanwhile do not accrue."""
    due = iso(next_slot(sched, store.now()))
    store.db.execute(
        "UPDATE schedules SET status = 'active', pause_reason = NULL, next_due_at = ?"
        " WHERE schedule_id = ?", (due, sched["schedule_id"]))
    return due


def pause(store, schedule_id, reason):
    store.db.execute(
        "UPDATE schedules SET status = 'paused', pause_reason = ? WHERE schedule_id = ?",
        (reason, schedule_id))


def pause_line_schedules(store, line_id):
    store.db.execute(
        "UPDATE schedules SET status = 'paused', pause_reason = ?"
        " WHERE line_id = ? AND status = 'active'", (LINE_PAUSED, line_id))


def resume_line_schedules(store, line_id):
    for sched in store.all(
        "SELECT * FROM schedules WHERE line_id = ? AND status = 'paused' AND pause_reason = ?",
        line_id, LINE_PAUSED,
    ):
        activate(store, sched)


# -- commands ------------------------------------------------------------
def _check_timing(cadence, at, weekday, day):
    v.choice(cadence, CADENCES, "--cadence")
    if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", at):
        raise Refusal("--at must be zero-padded 24h HH:MM (UTC)")
    if weekday is not None:
        if cadence != "weekly":
            raise Refusal("--weekday only applies to --cadence weekly")
        if not 0 <= weekday <= 6:
            raise Refusal("--weekday must be 0 (Monday) to 6 (Sunday)")
    if day is not None:
        if cadence != "monthly":
            raise Refusal("--day only applies to --cadence monthly")
        if not 1 <= day <= 28:
            raise Refusal("--day must be 1 to 28")


def create(store, line_id, question, decision_for, cadence, at, weekday, day, pause_after):
    v.text(question, "--question")
    v.text(decision_for, "--decision-for")
    v.integer(pause_after, "--pause-after", 1)
    _check_timing(cadence, at, weekday, day)
    sched = {"cadence": cadence, "at": at, "weekday": weekday or 0, "day": day or 1}
    with store.tx() as db:
        store.open_line(line_id)
        schedule_id, due = new_id("sched"), iso(next_slot(sched, store.now()))
        db.execute(
            "INSERT INTO schedules (schedule_id, line_id, question, decision_for, cadence, at,"
            " weekday, day, pause_after, status, next_due_at, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,'pending_approval',?,?)",
            (schedule_id, line_id, question, decision_for, cadence, at, sched["weekday"],
             sched["day"], pause_after, due, store.stamp()))
    return {"schedule_id": schedule_id, "line_id": line_id, "status": "pending_approval",
            "next_due_at": due}


def _require(store, schedule_id, status):
    sched = store.schedule(schedule_id)
    if sched["status"] != status:
        raise Refusal(f"schedule {schedule_id} is {sched['status']}, not {status}")
    return sched


def approve_or_resume(store, schedule_id, required_status):
    with store.tx():
        due = activate(store, _require(store, schedule_id, required_status))
    return {"schedule_id": schedule_id, "status": "active", "next_due_at": due}


def pause_command(store, schedule_id, reason):
    v.text(reason, "--reason")
    with store.tx():
        _require(store, schedule_id, "active")
        pause(store, schedule_id, reason)
    return {"schedule_id": schedule_id, "status": "paused", "pause_reason": reason}


def update(store, schedule_id, question, cadence, at, weekday, day):
    """Any update needs a fresh approval, whatever the status was before."""
    v.optional_text(question, "--question")
    with store.tx() as db:
        old = store.schedule(schedule_id)
        new = {"question": question or old["question"], "cadence": cadence or old["cadence"],
               "at": old["at"] if at is None else at,
               "weekday": old["weekday"] if weekday is None else weekday,
               "day": old["day"] if day is None else day}
        _check_timing(new["cadence"], new["at"], weekday, day)
        due = iso(next_slot(new, store.now()))
        db.execute(
            "UPDATE schedules SET question = ?, cadence = ?, at = ?, weekday = ?, day = ?,"
            " status = 'pending_approval', pause_reason = NULL, next_due_at = ?"
            " WHERE schedule_id = ?", (*new.values(), due, schedule_id))
    return {"schedule_id": schedule_id, "status": "pending_approval",
            "approval_reset": old["status"] == "active", "next_due_at": due}


def list_schedules(store, line_id):
    if line_id is not None:
        store.line(line_id)
    keys = ("schedule_id", "line_id", "question", "cadence", "at", "status", "pause_reason",
            "last_run_at", "next_due_at")
    rows = store.all(
        "SELECT * FROM schedules WHERE ?1 IS NULL OR line_id = ?1 ORDER BY seq", line_id)
    return {"schedules": [{k: r[k] for k in keys} for r in rows]}


def tick(store):
    """Create at most one task per due schedule. Safe to run concurrently."""
    created, skipped = [], []
    now = store.now()
    with store.tx() as db:
        for sched in store.all(
            "SELECT s.* FROM schedules s JOIN lines l USING (line_id)"
            " WHERE s.status = 'active' AND l.status = 'open' ORDER BY s.seq"
        ):
            oldest_due = parse_time(sched["next_due_at"], "next_due_at")
            if now < oldest_due:
                continue
            schedule_id, upcoming = sched["schedule_id"], iso(next_slot(sched, now))
            unfinished = store.one(
                "SELECT task_id FROM tasks WHERE schedule_id = ? AND status = 'open'"
                " ORDER BY seq LIMIT 1", schedule_id)
            if unfinished:
                skipped.append({"schedule_id": schedule_id, "open_task_id": unfinished["task_id"]})
                db.execute("UPDATE schedules SET next_due_at = ? WHERE schedule_id = ?",
                           (upcoming, schedule_id))
                continue
            slots = count_slots(sched, oldest_due, now)
            late = slots > 1 or now - oldest_due > LATE_AFTER
            task_id = insert_task(store, sched["line_id"], sched["question"],
                                  sched["decision_for"], schedule_id=schedule_id, late=late)
            db.execute(
                "UPDATE schedules SET last_run_at = ?, next_due_at = ? WHERE schedule_id = ?",
                (iso(now), upcoming, schedule_id))
            created.append({"task_id": task_id, "schedule_id": schedule_id, "late": late,
                            "slots_covered": slots})
    return {"now": iso(now), "created_tasks": created, "skipped_open": skipped, "auto_paused": []}


def register(cli):
    def timing(p, required):
        p.add_argument("--cadence", choices=CADENCES, required=required)
        p.add_argument("--at", metavar="HH:MM", required=required, help="UTC, zero-padded 24h")
        p.add_argument("--weekday", type=int, metavar="0-6", help="weekly only; 0 is Monday")
        p.add_argument("--day", type=int, metavar="1-28", help="monthly only")

    p = cli.command(
        "schedule create",
        lambda s, a: create(s, a.line, a.question, a.decision_for, a.cadence, a.at, a.weekday,
                            a.day, a.pause_after),
        "propose a recurring question (needs approval)")
    p.add_argument("--line", required=True)
    p.add_argument("--question", required=True)
    p.add_argument("--decision-for", required=True)
    timing(p, True)
    p.add_argument("--pause-after", type=int, default=3, metavar="N",
                   help="pause after N unanswered decisions in a row")
    p = cli.command("schedule approve",
                    lambda s, a: approve_or_resume(s, a.schedule_id, "pending_approval"),
                    "approve a pending schedule")
    p.add_argument("schedule_id")
    p = cli.command(
        "schedule update",
        lambda s, a: update(s, a.schedule_id, a.question, a.cadence, a.at, a.weekday, a.day),
        "change a schedule (always resets approval)")
    p.add_argument("schedule_id")
    p.add_argument("--question")
    timing(p, False)
    p = cli.command("schedule pause", lambda s, a: pause_command(s, a.schedule_id, a.reason),
                    "pause an active schedule")
    p.add_argument("schedule_id")
    p.add_argument("--reason", default="manual")
    p = cli.command("schedule resume", lambda s, a: approve_or_resume(s, a.schedule_id, "paused"),
                    "resume a paused schedule")
    p.add_argument("schedule_id")
    p = cli.command("schedule list", lambda s, a: list_schedules(s, a.line), "list schedules")
    p.add_argument("--line")
    cli.command("tick", lambda s, a: tick(s), "create tasks for schedules that are due")
