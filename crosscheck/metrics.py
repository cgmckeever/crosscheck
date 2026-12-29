"""Epic 4.3 & 4.5: Token/cost metrics recording, token brake enforcement, metrics aggregation, and status."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import new_id, require_line, require_task
from crosscheck.errors import CrossCheckError
from crosscheck.notify import DEFAULT_NOTIFY_TIMEOUT, send_notification
from crosscheck.reviews import create_checkin
from crosscheck.scheduler import pause_active_schedules_for_line

VALID_ROLES = frozenset({"writer", "reviewer", "planner", "synthesizer"})


def _validate_non_neg_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise CrossCheckError(f"'{name}' must be a non-negative integer.")
    return val


def record_tokens(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    role: str,
    now: datetime,
    task_id: str | None = None,
    tokens_in: int = 0,
    tokens_out: int | None = None,
    tokens_cached: int = 0,
    duration_ms: int = 0,
    cost_usd: float | None = None,
    adapter: str = "",
    model: str = "",
    outcome: str = "",
    notify_cmd: str | None = None,
    notify_timeout: float = DEFAULT_NOTIFY_TIMEOUT,
    enforce_brake: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Record a metric row and enforce the fail-closed output-token brake on active chartered open lines.

    Returns (public_result_dict, notification_sent_bool).
    """
    line = require_line(conn, line_id)
    if role not in VALID_ROLES:
        raise CrossCheckError(
            f"Invalid role '{role}': must be one of writer, reviewer, planner, synthesizer."
        )
    if task_id is not None:
        task = require_task(conn, task_id)
        if task["line_id"] != line_id:
            raise CrossCheckError(
                f"Task '{task_id}' belongs to line '{task['line_id']}', not '{line_id}'."
            )

    t_in = _validate_non_neg_int(tokens_in, "tokens_in")
    t_cached = _validate_non_neg_int(tokens_cached, "tokens_cached")
    dur = _validate_non_neg_int(duration_ms, "duration_ms")

    t_out: int | None = None
    if tokens_out is not None:
        t_out = _validate_non_neg_int(tokens_out, "tokens_out")

    c_usd: float | None = None
    if cost_usd is not None:
        if isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)) or float(cost_usd) < 0:
            raise CrossCheckError("'cost_usd' must be a non-negative number or null.")
        c_usd = float(cost_usd)

    metric_id = new_id("met")
    ts = format_timestamp(now)

    conn.execute(
        """
        INSERT INTO metrics (
            metric_id, line_id, task_id, role,
            tokens_in, tokens_out, tokens_cached, duration_ms,
            cost_usd, adapter, model, outcome, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            metric_id,
            line_id,
            task_id,
            role,
            t_in,
            t_out,
            t_cached,
            dur,
            c_usd,
            adapter or "",
            model or "",
            outcome or "",
            ts,
        ),
    )

    charter_row = conn.execute(
        "SELECT * FROM charters WHERE line_id = ?",
        (line_id,),
    ).fetchone()

    output_tokens_since = int(charter_row["output_tokens_since_checkin"]) if charter_row else 0
    limit_tripped = False
    checkin_id: str | None = None
    line_status = line["status"]
    notif_sent = False

    if (
        enforce_brake
        and charter_row is not None
        and charter_row["status"] == "active"
        and line["status"] == "open"
    ):
        cfg = json.loads(charter_row["charter_json"])
        max_out = int(cfg["max_output_tokens"])
        if t_out is not None:
            output_tokens_since += t_out
            conn.execute(
                """
                UPDATE charters
                SET output_tokens_since_checkin = ?, updated_at = ?
                WHERE line_id = ?
                """,
                (output_tokens_since, ts, line_id),
            )

        if t_out is None or output_tokens_since >= max_out:
            limit_tripped = True
            line_status = "paused"
            conn.execute(
                """
                UPDATE charters
                SET token_limit_tripped = 1, updated_at = ?
                WHERE line_id = ?
                """,
                (ts, line_id),
            )
            conn.execute(
                "UPDATE lines SET status = 'paused', updated_at = ? WHERE line_id = ?",
                (ts, line_id),
            )
            pause_active_schedules_for_line(
                conn, line_id=line_id, now=now, reason="line_paused_or_limit"
            )
            reason_msg = (
                "Output token count was omitted/null (fail-closed)."
                if t_out is None
                else f"Cumulative output tokens ({output_tokens_since}) reached cap ({max_out})."
            )
            checkin_id = create_checkin(
                conn,
                line_id=line_id,
                task_id=task_id,
                kind="limit_tokens",
                title=f"Token limit reached on line '{line_id}'",
                summary=reason_msg,
                now=now,
                commit=False,
            )
            conn.commit()
            notif_sent = send_notification(
                conn,
                event="checkin_needed",
                now=now,
                line_id=line_id,
                task_id=task_id,
                title=f"Check-in needed: token limit on {line_id}",
                summary=reason_msg,
                recommended_action="Review spend and approve continue if desired.",
                reply_cmd=f"crosscheck checkin approve {checkin_id} --action continue",
                notify_cmd=notify_cmd,
                notify_timeout=notify_timeout,
            )
        else:
            conn.commit()
    else:
        conn.commit()

    return (
        {
            "metric_id": metric_id,
            "line_id": line_id,
            "output_tokens_since_checkin": output_tokens_since,
            "limit_tripped": limit_tripped,
            "checkin_id": checkin_id,
            "line_status": line_status,
        },
        notif_sent,
    )


def get_metrics(conn: sqlite3.Connection, *, line_id: str | None = None) -> dict[str, Any]:
    if line_id is not None:
        require_line(conn, line_id)
        scope = line_id
        m_rows = conn.execute(
            "SELECT * FROM metrics WHERE line_id = ? ORDER BY seq ASC",
            (line_id,),
        ).fetchall()
        rep_approved = conn.execute(
            "SELECT COUNT(*) AS c FROM reports WHERE line_id = ? AND status = 'approved'",
            (line_id,),
        ).fetchone()["c"]
        rep_returned = conn.execute(
            "SELECT COUNT(*) AS c FROM reports WHERE line_id = ? AND status = 'returned'",
            (line_id,),
        ).fetchone()["c"]
        rounds = conn.execute(
            "SELECT COUNT(*) AS c FROM reports WHERE line_id = ? AND round_counted = 1",
            (line_id,),
        ).fetchone()["c"]
        forks = conn.execute(
            "SELECT COUNT(*) AS c FROM lines WHERE parent_line_id = ?",
            (line_id,),
        ).fetchone()["c"]
    else:
        scope = "all"
        m_rows = conn.execute("SELECT * FROM metrics ORDER BY seq ASC").fetchall()
        rep_approved = conn.execute(
            "SELECT COUNT(*) AS c FROM reports WHERE status = 'approved'"
        ).fetchone()["c"]
        rep_returned = conn.execute(
            "SELECT COUNT(*) AS c FROM reports WHERE status = 'returned'"
        ).fetchone()["c"]
        rounds = conn.execute(
            "SELECT COUNT(*) AS c FROM reports WHERE round_counted = 1"
        ).fetchone()["c"]
        forks = conn.execute(
            "SELECT COUNT(*) AS c FROM lines WHERE parent_line_id IS NOT NULL"
        ).fetchone()["c"]

    total_dur = 0
    total_in = 0
    total_out = 0
    total_cached = 0
    total_costs: list[float] = []

    by_role_acc: dict[str, dict[str, Any]] = {}
    by_task_order: list[str] = []
    by_task_acc: dict[str, dict[str, Any]] = {}

    for r in m_rows:
        dur = int(r["duration_ms"])
        t_in = int(r["tokens_in"])
        t_out = int(r["tokens_out"]) if r["tokens_out"] is not None else 0
        t_cached = int(r["tokens_cached"])
        c_val = float(r["cost_usd"]) if r["cost_usd"] is not None else None

        total_dur += dur
        total_in += t_in
        total_out += t_out
        total_cached += t_cached
        if c_val is not None:
            total_costs.append(c_val)

        role = r["role"]
        if role not in by_role_acc:
            by_role_acc[role] = {
                "duration_ms": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "tokens_cached": 0,
                "_costs": [],
                "count": 0,
            }
        ra = by_role_acc[role]
        ra["duration_ms"] += dur
        ra["tokens_in"] += t_in
        ra["tokens_out"] += t_out
        ra["tokens_cached"] += t_cached
        if c_val is not None:
            ra["_costs"].append(c_val)
        ra["count"] += 1

        tid = r["task_id"]
        if tid is not None:
            if tid not in by_task_acc:
                by_task_order.append(tid)
                by_task_acc[tid] = {
                    "task_id": tid,
                    "line_id": r["line_id"],
                    "duration_ms": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "tokens_cached": 0,
                    "_costs": [],
                    "adapter": r["adapter"],
                    "model": r["model"],
                }
            ta = by_task_acc[tid]
            ta["duration_ms"] += dur
            ta["tokens_in"] += t_in
            ta["tokens_out"] += t_out
            ta["tokens_cached"] += t_cached
            if c_val is not None:
                ta["_costs"].append(c_val)
            ta["adapter"] = r["adapter"]
            ta["model"] = r["model"]

    by_role: dict[str, dict[str, Any]] = {}
    for role, ra in by_role_acc.items():
        costs = ra["_costs"]
        by_role[role] = {
            "duration_ms": ra["duration_ms"],
            "tokens_in": ra["tokens_in"],
            "tokens_out": ra["tokens_out"],
            "tokens_cached": ra["tokens_cached"],
            "cost_usd": sum(costs) if costs else None,
            "count": ra["count"],
        }

    by_task: list[dict[str, Any]] = []
    for tid in by_task_order:
        ta = by_task_acc[tid]
        costs = ta["_costs"]
        by_task.append(
            {
                "task_id": ta["task_id"],
                "line_id": ta["line_id"],
                "duration_ms": ta["duration_ms"],
                "tokens_in": ta["tokens_in"],
                "tokens_out": ta["tokens_out"],
                "tokens_cached": ta["tokens_cached"],
                "cost_usd": sum(costs) if costs else None,
                "adapter": ta["adapter"],
                "model": ta["model"],
            }
        )

    avg_tokens_out_per_report = (
        float(total_out) / float(rep_approved) if rep_approved > 0 else 0.0
    )
    avg_duration_ms_per_task = (
        float(sum(t["duration_ms"] for t in by_task)) / float(len(by_task))
        if by_task
        else 0.0
    )

    return {
        "scope": scope,
        "totals": {
            "duration_ms": total_dur,
            "tokens_in": total_in,
            "tokens_out": total_out,
            "tokens_cached": total_cached,
            "cost_usd": sum(total_costs) if total_costs else None,
            "reports_approved": int(rep_approved),
            "reports_returned": int(rep_returned),
            "rounds": int(rounds),
            "forks": int(forks),
            "avg_tokens_out_per_report": avg_tokens_out_per_report,
            "avg_duration_ms_per_task": avg_duration_ms_per_task,
        },
        "by_role": by_role,
        "by_task": by_task,
    }


def get_status(conn: sqlite3.Connection, *, line_id: str | None = None) -> dict[str, Any]:
    if line_id is not None:
        require_line(conn, line_id)
        line_rows = conn.execute(
            "SELECT * FROM lines WHERE line_id = ? ORDER BY seq ASC",
            (line_id,),
        ).fetchall()
        open_checkins = conn.execute(
            "SELECT COUNT(*) AS c FROM checkins WHERE line_id = ? AND status = 'open'",
            (line_id,),
        ).fetchone()["c"]
        active_schedules = conn.execute(
            "SELECT COUNT(*) AS c FROM schedules WHERE line_id = ? AND status = 'active'",
            (line_id,),
        ).fetchone()["c"]
    else:
        line_rows = conn.execute("SELECT * FROM lines ORDER BY seq ASC").fetchall()
        open_checkins = conn.execute(
            "SELECT COUNT(*) AS c FROM checkins WHERE status = 'open'"
        ).fetchone()["c"]
        active_schedules = conn.execute(
            "SELECT COUNT(*) AS c FROM schedules WHERE status = 'active'"
        ).fetchone()["c"]

    lines_out: list[dict[str, Any]] = []
    for lrow in line_rows:
        lid = lrow["line_id"]
        ch = conn.execute(
            "SELECT status, rounds_since_checkin, output_tokens_since_checkin FROM charters WHERE line_id = ?",
            (lid,),
        ).fetchone()
        open_tasks = conn.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE line_id = ? AND status = 'open'",
            (lid,),
        ).fetchone()["c"]
        lines_out.append(
            {
                "line_id": lid,
                "title": lrow["title"],
                "status": lrow["status"],
                "charter_status": ch["status"] if ch is not None else None,
                "open_tasks": int(open_tasks),
                "rounds_since_checkin": int(ch["rounds_since_checkin"]) if ch is not None else 0,
                "output_tokens_since_checkin": int(ch["output_tokens_since_checkin"]) if ch is not None else 0,
            }
        )

    return {
        "lines": lines_out,
        "open_checkins": int(open_checkins),
        "active_schedules": int(active_schedules),
    }
