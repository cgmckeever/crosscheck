"""Token and time accounting: the token brake, totals and status."""

import json
import sqlite3
from datetime import datetime

from .charters import active_charter, get_charter
from .checkins import halt_line
from .clock import format_utc
from .errors import CrossCheckError
from .notify import Notifier, checkin_needed
from .store import Store, new_id

ROLES = ("writer", "reviewer", "planner", "synthesizer")
_SUMS = (
    "coalesce(sum(duration_ms), 0) AS duration_ms, coalesce(sum(tokens_in), 0) AS tokens_in,"
    " coalesce(sum(tokens_out), 0) AS tokens_out,"
    " coalesce(sum(tokens_cached), 0) AS tokens_cached, sum(cost_usd) AS cost_usd"
)


def tokens_record(
    store: Store, now: datetime, *, line_id: str, role: str, notifier: Notifier,
    task_id: str | None = None, tokens_in: int = 0, tokens_out: int | None = None,
    tokens_cached: int = 0, duration_ms: int = 0, cost_usd: float | None = None,
    adapter: str = "", model: str = "", outcome: str = "",
) -> dict:
    """Append a metric row, halting an active line that is over budget.

    Unknown output usage (None) also halts it: a budget that cannot be measured
    cannot be enforced.
    """
    metric_id = new_id("metric")
    checkin_id = event = None
    with store.transaction():
        line = store.get_line(line_id)
        if task_id is not None and store.get_task(task_id)["line_id"] != line_id:
            raise CrossCheckError(f"task {task_id} is not in line {line_id}")
        store.conn.execute(
            "INSERT INTO metrics (metric_id, line_id, task_id, role, duration_ms, tokens_in,"
            " tokens_out, tokens_cached, cost_usd, adapter, model, outcome, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (metric_id, line_id, task_id, role, duration_ms, tokens_in, tokens_out,
             tokens_cached, cost_usd, adapter, model, outcome, format_utc(now)),
        )
        store.conn.execute(
            "UPDATE charters SET output_tokens_since_checkin = output_tokens_since_checkin + ?"
            " WHERE line_id = ?", (tokens_out or 0, line_id)
        )
        charter = active_charter(store, line_id)
        if charter is not None and line["status"] == "open":
            if tokens_out is None:
                checkin_id, event = trip_token_limit(
                    store, now, line, f"A {role} call did not report its output tokens.",
                    task_id=task_id)
            elif over_token_limit(charter):
                checkin_id, event = trip_token_limit(store, now, line, task_id=task_id)
        spent = _output_tokens(store, line_id)
        line_status = store.get_line(line_id)["status"]
    if event:
        notifier.send(store, now, **event)
    return {
        "metric_id": metric_id,
        "line_id": line_id,
        "output_tokens_since_checkin": spent,
        "limit_tripped": checkin_id is not None,
        "checkin_id": checkin_id,
        "line_status": line_status,
    }


def over_token_limit(charter: sqlite3.Row) -> bool:
    cap = json.loads(charter["body_json"])["max_output_tokens"]
    return bool(charter["token_limit_tripped"]) or charter["output_tokens_since_checkin"] >= cap


def trip_token_limit(
    store: Store, now: datetime, line: sqlite3.Row, summary: str | None = None, *,
    task_id: str | None = None, report_id: str | None = None,
) -> tuple[str, dict]:
    """Pause the line for its token limit.

    Returns the check-in and the event to send after the caller commits.
    """
    line_id = line["line_id"]
    if summary is None:
        charter = get_charter(store, line_id)
        cap = json.loads(charter["body_json"])["max_output_tokens"]
        summary = (f"{charter['output_tokens_since_checkin']} output tokens used since the last"
                   f" check-in; the charter allows {cap}.")
    store.conn.execute("UPDATE charters SET token_limit_tripped = 1 WHERE line_id = ?", (line_id,))
    title = f"Token limit: {line['title']}"
    checkin_id = halt_line(
        store, now, line_id=line_id, line_status="paused", kind="limit_tokens", title=title,
        summary=summary, task_id=task_id, report_id=report_id,
    )
    return checkin_id, checkin_needed(line_id, checkin_id, title, summary, task_id=task_id,
                                      report_id=report_id)


def _output_tokens(store: Store, line_id: str) -> int:
    """The charter's counter or, on a line without one, everything recorded so far."""
    charter = get_charter(store, line_id)
    if charter is not None:
        return charter["output_tokens_since_checkin"]
    return store.conn.execute(
        "SELECT coalesce(sum(tokens_out), 0) FROM metrics WHERE line_id = ?", (line_id,)
    ).fetchone()[0]


def metrics(store: Store, line_id: str | None) -> dict:
    if line_id is not None:
        store.get_line(line_id)

    def rows(query: str) -> list[dict]:
        return [dict(row) for row in store.conn.execute(query, {"line": line_id})]

    in_scope = "line_id = coalesce(:line, line_id)"
    totals = rows(f"SELECT {_SUMS} FROM metrics WHERE {in_scope}")[0]
    totals |= rows(
        "SELECT coalesce(sum(reports.status = 'approved'), 0) AS reports_approved,"
        " coalesce(sum(reports.status = 'returned'), 0) AS reports_returned"
        f" FROM reports JOIN tasks USING (task_id) WHERE {in_scope}"
    )[0]
    totals |= rows(f"SELECT count(*) AS rounds FROM counted_rounds WHERE {in_scope}")[0]
    totals |= rows("SELECT count(*) AS forks FROM lines"
                   " WHERE parent_line_id = coalesce(:line, parent_line_id)")[0]
    by_role = {
        row.pop("role"): row
        for row in rows(f"SELECT role, {_SUMS}, count(*) AS count FROM metrics"
                        f" WHERE {in_scope} GROUP BY role ORDER BY min(seq)")
    }
    # With a single max(), SQLite takes bare columns (adapter, model) from that row.
    by_task = rows(
        f"SELECT task_id, line_id, {_SUMS}, adapter, model, max(seq) AS latest FROM metrics"
        f" WHERE task_id IS NOT NULL AND {in_scope} GROUP BY task_id ORDER BY latest"
    )
    for row in by_task:
        del row["latest"]
    totals["avg_tokens_out_per_report"] = _average(
        totals["tokens_out"], totals["reports_approved"])
    totals["avg_duration_ms_per_task"] = _average(
        sum(row["duration_ms"] for row in by_task), len(by_task))
    return {"scope": line_id or "all", "totals": totals, "by_role": by_role, "by_task": by_task}


def _average(total: int, count: int) -> float:
    return total / count if count else 0.0


def status(store: Store, line_id: str | None) -> dict:
    if line_id is not None:
        store.get_line(line_id)

    def count(query: str) -> int:
        return store.conn.execute(
            f"SELECT count(*) FROM {query} AND line_id = coalesce(?, line_id)", (line_id,)
        ).fetchone()[0]

    lines = store.conn.execute(
        "SELECT line_id, title, lines.status, charters.status AS charter_status,"
        " (SELECT count(*) FROM tasks WHERE tasks.line_id = lines.line_id"
        " AND tasks.status = 'open') AS open_tasks,"
        " coalesce(rounds_since_checkin, 0) AS rounds_since_checkin"
        " FROM lines LEFT JOIN charters USING (line_id)"
        " WHERE line_id = coalesce(?, line_id) ORDER BY seq", (line_id,)
    ).fetchall()
    return {
        "lines": [
            {**dict(row), "output_tokens_since_checkin": _output_tokens(store, row["line_id"])}
            for row in lines
        ],
        "open_checkins": count("checkins WHERE status = 'open'"),
        "active_schedules": count("schedules WHERE status = 'active'"),
    }
