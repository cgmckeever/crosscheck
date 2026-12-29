"""Check-ins: the human side of every pause, fork and decision."""

from . import schedules
from . import validate as v
from .store import new_id
from .validate import Refusal

ACTIONS = ("continue", "approve", "drop")
# Kinds where `continue` clears the brakes and reopens the line.
RESTART_KINDS = ("limit_rounds", "limit_tokens", "empty_rounds", "escalation", "worker_failed")


def open_checkin(store, line_id, kind, title, summary, *, task_id=None, report_id=None,
                 schedule_id=None):
    checkin_id = new_id("chk")
    store.db.execute(
        "INSERT INTO checkins (checkin_id, line_id, task_id, report_id, schedule_id, kind, title,"
        " summary, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (checkin_id, line_id, task_id, report_id, schedule_id, kind, title, summary,
         store.stamp()))
    return checkin_id


def list_checkins(store, line_id, status):
    if line_id is not None:
        store.line(line_id)
    keys = ("checkin_id", "line_id", "task_id", "report_id", "schedule_id", "kind", "status",
            "title", "summary", "action", "note")
    rows = store.all(
        "SELECT * FROM checkins WHERE (?1 IS NULL OR line_id = ?1)"
        " AND (?2 IS NULL OR status = ?2) ORDER BY seq", line_id, status)
    return {"checkins": [{k: r[k] for k in keys} for r in rows]}


def _restart_line(store, line_id):
    # A line that a human closed in the meantime stays closed.
    if store.line(line_id)["status"] == "closed":
        return
    store.db.execute(
        "UPDATE lines SET status = 'open', rounds_since_checkin = 0,"
        " output_tokens_since_checkin = 0, empty_rounds_streak = 0, token_limit_tripped = 0"
        " WHERE line_id = ?", (line_id,))
    schedules.resume_line_schedules(store, line_id)


def resolve(store, checkin_id, action, note):
    v.choice(action, ACTIONS, "--action")
    with store.tx() as db:
        item = store.checkin(checkin_id)
        if item["status"] == "resolved":
            raise Refusal(f"check-in {checkin_id} is already resolved")
        db.execute(
            "UPDATE checkins SET status = 'resolved', action = ?, note = ?, resolved_at = ?"
            " WHERE checkin_id = ?", (action, note, store.stamp(), checkin_id))
        line_id, kind = item["line_id"], item["kind"]
        if kind in RESTART_KINDS and action == "continue":
            _restart_line(store, line_id)
        elif kind == "unanswered_decisions" and action == "continue":
            sched = store.schedule(item["schedule_id"])
            if sched["status"] == "paused" and sched["pause_reason"] == schedules.UNANSWERED:
                schedules.activate(store, sched)
        elif kind == "fork_approval" and action in ("approve", "drop"):
            if store.line(line_id)["status"] == "pending_approval":
                store.set_line_status(line_id, "open" if action == "approve" else "stopped")
        line_status = store.line(line_id)["status"]
    return {"checkin_id": checkin_id, "line_id": line_id, "status": "resolved", "action": action,
            "line_status": line_status}


def register(cli):
    p = cli.command("checkin list", lambda s, a: list_checkins(s, a.line, a.status),
                    "list items waiting for a human")
    p.add_argument("--line")
    p.add_argument("--status", choices=("open", "resolved"))
    p = cli.command("checkin approve", lambda s, a: resolve(s, a.checkin_id, a.action, a.note),
                    "answer a check-in")
    p.add_argument("checkin_id")
    p.add_argument("--action", choices=ACTIONS, required=True)
    p.add_argument("--note")
