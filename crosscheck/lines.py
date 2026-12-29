"""Epic 1: Line and Task lifecycle operations."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import new_id, require_line, require_task
from crosscheck.errors import CrossCheckError


def _require_non_empty(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CrossCheckError(f"'{field_name}' must be a non-empty string.")
    return value.strip()


def create_line(
    conn: sqlite3.Connection,
    *,
    title: str,
    goal: str,
    now: datetime,
    status: str = "open",
    parent_line_id: str | None = None,
    parent_report_id: str | None = None,
    parent_finding_id: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    clean_title = _require_non_empty(title, "title")
    clean_goal = _require_non_empty(goal, "goal")
    line_id = new_id("line")
    ts = format_timestamp(now)
    conn.execute(
        """
        INSERT INTO lines (
            line_id, title, goal, status,
            parent_line_id, parent_report_id, parent_finding_id,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            line_id,
            clean_title,
            clean_goal,
            status,
            parent_line_id,
            parent_report_id,
            parent_finding_id,
            ts,
            ts,
        ),
    )
    if commit:
        conn.commit()
    return {
        "line_id": line_id,
        "title": clean_title,
        "goal": clean_goal,
        "status": status,
    }


def list_lines(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT line_id, title, goal, status,
               parent_line_id, parent_report_id, parent_finding_id
        FROM lines
        ORDER BY seq ASC
        """
    ).fetchall()
    return {
        "lines": [
            {
                "line_id": r["line_id"],
                "title": r["title"],
                "goal": r["goal"],
                "status": r["status"],
                "parent_line_id": r["parent_line_id"],
                "parent_report_id": r["parent_report_id"],
                "parent_finding_id": r["parent_finding_id"],
            }
            for r in rows
        ]
    }


def close_line(conn: sqlite3.Connection, *, line_id: str, now: datetime) -> dict[str, Any]:
    require_line(conn, line_id)
    ts = format_timestamp(now)
    conn.execute(
        "UPDATE lines SET status = 'closed', updated_at = ? WHERE line_id = ?",
        (ts, line_id),
    )
    conn.commit()
    return {"line_id": line_id, "status": "closed"}


def check_open_question_cap(conn: sqlite3.Connection, line_id: str) -> None:
    """Enforce active charter's max_open_questions cap if present."""
    charter_row = conn.execute(
        "SELECT status, charter_json FROM charters WHERE line_id = ?",
        (line_id,),
    ).fetchone()
    if charter_row is not None and charter_row["status"] == "active":
        cfg = json.loads(charter_row["charter_json"])
        max_open = int(cfg["max_open_questions"])
        open_count = conn.execute(
            "SELECT COUNT(*) AS cnt FROM tasks WHERE line_id = ? AND status = 'open'",
            (line_id,),
        ).fetchone()["cnt"]
        if open_count >= max_open:
            raise CrossCheckError(
                f"limit_open_questions: line '{line_id}' already has {open_count} open task(s) "
                f"(cap: {max_open})."
            )


def create_task(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    question: str,
    decision_for: str,
    now: datetime,
    author: str | None = None,
    scheduled: bool = False,
    schedule_id: str | None = None,
    late: bool = False,
    check_charter_cap: bool = True,
    commit: bool = True,
) -> dict[str, Any]:
    line = require_line(conn, line_id)
    if line["status"] != "open":
        raise CrossCheckError(
            f"Cannot create task on line '{line_id}': line status is '{line['status']}' (must be 'open')."
        )
    clean_q = _require_non_empty(question, "question")
    clean_df = _require_non_empty(decision_for, "decision_for")

    clean_author: str | None = None
    if author is not None:
        if not isinstance(author, str) or not author.strip():
            raise CrossCheckError("'author' must be non-empty when provided.")
        clean_author = author.strip()

    if check_charter_cap:
        check_open_question_cap(conn, line_id)

    task_id = new_id("task")
    ts = format_timestamp(now)
    conn.execute(
        """
        INSERT INTO tasks (
            task_id, line_id, question, decision_for, author,
            status, scheduled, schedule_id, late, created_at
        ) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)
        """,
        (
            task_id,
            line_id,
            clean_q,
            clean_df,
            clean_author,
            1 if scheduled else 0,
            schedule_id,
            1 if late else 0,
            ts,
        ),
    )
    if commit:
        conn.commit()
    return {
        "task_id": task_id,
        "line_id": line_id,
        "question": clean_q,
        "decision_for": clean_df,
        "author": clean_author,
        "status": "open",
    }


def _task_row_to_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "task_id": r["task_id"],
        "line_id": r["line_id"],
        "question": r["question"],
        "decision_for": r["decision_for"],
        "author": r["author"],
        "status": r["status"],
        "scheduled": bool(r["scheduled"]),
        "schedule_id": r["schedule_id"],
        "late": bool(r["late"]),
    }


def list_tasks(conn: sqlite3.Connection, *, line_id: str | None = None) -> dict[str, Any]:
    if line_id is not None:
        require_line(conn, line_id)
        rows = conn.execute(
            "SELECT * FROM tasks WHERE line_id = ? ORDER BY seq ASC",
            (line_id,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM tasks ORDER BY seq ASC").fetchall()
    return {"tasks": [_task_row_to_dict(r) for r in rows]}


def show_task(conn: sqlite3.Connection, *, task_id: str) -> dict[str, Any]:
    task = require_task(conn, task_id)
    src_rows = conn.execute(
        """
        SELECT source_id, url, final_url, file_path, sha256,
               truncated, redactions_count, fetched_at
        FROM sources
        WHERE task_id = ?
        ORDER BY seq ASC
        """,
        (task_id,),
    ).fetchall()
    rep_rows = conn.execute(
        """
        SELECT report_id, author, status, changed, report_path
        FROM reports
        WHERE task_id = ?
        ORDER BY seq ASC
        """,
        (task_id,),
    ).fetchall()
    return {
        "task": _task_row_to_dict(task),
        "sources": [
            {
                "source_id": s["source_id"],
                "url": s["url"],
                "final_url": s["final_url"],
                "file_path": s["file_path"],
                "sha256": s["sha256"],
                "truncated": bool(s["truncated"]),
                "redactions_count": int(s["redactions_count"]),
                "fetched_at": s["fetched_at"],
            }
            for s in src_rows
        ],
        "reports": [
            {
                "report_id": r["report_id"],
                "author": r["author"],
                "status": r["status"],
                "changed": bool(r["changed"]),
                "report_path": r["report_path"],
            }
            for r in rep_rows
        ],
    }
