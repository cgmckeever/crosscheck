"""The one way a line gets halted: status, schedules, check-in and event together."""

from . import notify, schedules
from .checkins import open_checkin


def halt(store, line_id, status, kind, title, summary, *, event="checkin_needed", task_id=None,
         report_id=None, reply_action="continue"):
    """Call inside store.tx(). Returns the check-in ID."""
    store.set_line_status(line_id, status)
    schedules.pause_line_schedules(store, line_id)
    checkin_id = open_checkin(store, line_id, kind, title, summary, task_id=task_id,
                              report_id=report_id)
    advice = ("Review the summary, then continue the line or leave it halted."
              if reply_action == "continue" else "Acknowledge.")
    notify.queue(store, event, line_id, title, summary, advice, task_id=task_id,
                 report_id=report_id, reply=(checkin_id, reply_action))
    return checkin_id


def trip_tokens(store, line, used, cap, why=None):
    store.db.execute("UPDATE lines SET token_limit_tripped = 1 WHERE line_id = ?",
                     (line["line_id"],))
    return halt(store, line["line_id"], "paused", "limit_tokens",
                f"Token limit reached: {line['title']}",
                why or f"{used} output tokens used since the last check-in (limit {cap}).")
