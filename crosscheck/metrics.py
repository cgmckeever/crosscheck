"""Token recording with its fail-closed brake, plus metrics and status rollups (E4.3, E4.5)."""

import math

from .review import halt_line
from .util import Refusal, new_id

ROLES = ("writer", "reviewer", "planner", "synthesizer")


def trip_token_limit(app, line_id, summary, task_id=None, report_id=None):
    app.conn.execute("UPDATE lines SET token_limit_tripped = 1 WHERE line_id = ?", (line_id,))
    title = f"Token limit reached: {app.line(line_id)['title']}"
    return halt_line(app, line_id, "paused", "limit_tokens", title, summary, task_id=task_id, report_id=report_id)


def record(
    app,
    line_id,
    role,
    task_id=None,
    tokens_in=0,
    tokens_out=None,
    tokens_cached=0,
    duration_ms=0,
    cost_usd=None,
    adapter="",
    model="",
    outcome="ok",
    brake=True,
):
    """Append one metric row. brake=False only logs, for worker calls that already failed."""
    with app.tx():
        app.line(line_id)
        if task_id is not None and app.task(task_id)["line_id"] != line_id:
            raise Refusal(f"task {task_id} does not belong to line {line_id}")
        metric_id = new_id("met")
        app.insert(
            "metrics",
            metric_id=metric_id,
            line_id=line_id,
            task_id=task_id,
            role=role,
            duration_ms=duration_ms,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_cached=tokens_cached,
            cost_usd=cost_usd,
            adapter=adapter,
            model=model,
            outcome=outcome,
            created_at=app.stamp(),
        )
        app.conn.execute(
            "UPDATE lines SET output_tokens_since_checkin = output_tokens_since_checkin + ? WHERE line_id = ?",
            (tokens_out or 0, line_id),
        )
        line = app.line(line_id)
        charter = app.active_charter(line_id)
        used = line["output_tokens_since_checkin"]
        checkin_id = None
        if brake and charter and line["status"] == "open":
            if tokens_out is None:
                checkin_id = trip_token_limit(
                    app, line_id, f"A {role} call did not report its output tokens, so the budget is unknown.", task_id
                )
            elif used >= charter["max_output_tokens"]:
                checkin_id = trip_token_limit(
                    app, line_id, f"{used} output tokens used of {charter['max_output_tokens']} allowed.", task_id
                )
        return {
            "metric_id": metric_id,
            "line_id": line_id,
            "output_tokens_since_checkin": used,
            "limit_tripped": checkin_id is not None,
            "checkin_id": checkin_id,
            "line_status": app.line(line_id)["status"],
        }


def _sum(rows):
    costs = [row["cost_usd"] for row in rows if row["cost_usd"] is not None]
    totals = {key: sum(row[key] or 0 for row in rows) for key in ("duration_ms", "tokens_in", "tokens_out", "tokens_cached")}
    totals["cost_usd"] = math.fsum(costs) if costs else None
    return totals


def _group(rows, key):
    groups = {}
    for row in rows:
        groups.setdefault(row[key], []).append(row)
    return groups


def summarize(app, line_id=None):
    if line_id is not None:
        app.line(line_id)
    scope = " WHERE (?1 IS NULL OR line_id = ?1)"
    rows = app.all(f"SELECT * FROM metrics{scope} ORDER BY seq", line_id)
    by_task = [
        {
            "task_id": task_id,
            "line_id": group[-1]["line_id"],
            **_sum(group),
            "adapter": group[-1]["adapter"],
            "model": group[-1]["model"],
        }
        for task_id, group in _group([row for row in rows if row["task_id"]], "task_id").items()
    ]
    totals = _sum(rows)
    approved = app.value(f"SELECT COUNT(*) FROM reports{scope} AND status = 'approved'", line_id)
    task_time = sum(task["duration_ms"] for task in by_task)
    totals.update(
        reports_approved=approved,
        reports_returned=app.value(f"SELECT COUNT(*) FROM reports{scope} AND status = 'returned'", line_id),
        rounds=app.value(f"SELECT COUNT(*) FROM reports{scope} AND round_counted = 1", line_id),
        forks=app.value(
            "SELECT COUNT(*) FROM lines WHERE parent_line_id IS NOT NULL AND (?1 IS NULL OR parent_line_id = ?1)",
            line_id,
        ),
        avg_tokens_out_per_report=totals["tokens_out"] / approved if approved else 0.0,
        avg_duration_ms_per_task=task_time / len(by_task) if by_task else 0.0,
    )
    by_role = {role: {**_sum(group), "count": len(group)} for role, group in _group(rows, "role").items()}
    return {"scope": line_id or "all", "totals": totals, "by_role": by_role, "by_task": by_task}


def status(app, line_id=None):
    if line_id is not None:
        app.line(line_id)
    scope = "(?1 IS NULL OR line_id = ?1)"
    lines = [
        {
            "line_id": row["line_id"],
            "title": row["title"],
            "status": row["status"],
            "charter_status": app.value("SELECT status FROM charters WHERE line_id = ?", row["line_id"]),
            "open_tasks": app.open_task_count(row["line_id"]),
            "rounds_since_checkin": row["rounds_since_checkin"],
            "output_tokens_since_checkin": row["output_tokens_since_checkin"],
        }
        for row in app.all(f"SELECT * FROM lines WHERE {scope} ORDER BY seq", line_id)
    ]
    return {
        "lines": lines,
        "open_checkins": app.value(f"SELECT COUNT(*) FROM checkins WHERE status = 'open' AND {scope}", line_id),
        "active_schedules": app.value(f"SELECT COUNT(*) FROM schedules WHERE status = 'active' AND {scope}", line_id),
    }
