"""Command implementations. Each returns the JSON-ready result object."""

import hashlib
import json
import sqlite3
from contextlib import ExitStack
from datetime import datetime

from . import fetcher
from .charters import require_question_room
from .clock import format_utc
from .errors import CrossCheckError
from .reports import render_markdown, validate_report
from .scrub import TRUNCATED, scrub
from .store import Store, new_file, new_id


def require_text(value: str, flag: str) -> str:
    if not value.strip():
        raise CrossCheckError(f"{flag} must not be empty")
    return value


def _task_dict(row: sqlite3.Row) -> dict:
    return {
        "task_id": row["task_id"],
        "line_id": row["line_id"],
        "question": row["question"],
        "decision_for": row["decision_for"],
        "author": row["author"],
        "status": row["status"],
        "scheduled": bool(row["scheduled"]),
        "schedule_id": row["schedule_id"],
        "late": bool(row["late"]),
    }


def line_create(store: Store, now: datetime, *, title: str, goal: str) -> dict:
    require_text(title, "--title")
    require_text(goal, "--goal")
    line_id = new_id("line")
    with store.transaction():
        store.conn.execute(
            "INSERT INTO lines (line_id, title, goal, status, created_at)"
            " VALUES (?, ?, ?, 'open', ?)",
            (line_id, title, goal, format_utc(now)),
        )
    return {"line_id": line_id, "title": title, "goal": goal, "status": "open"}


def line_list(store: Store) -> dict:
    rows = store.conn.execute(
        "SELECT line_id, title, goal, status, parent_line_id, parent_report_id,"
        " parent_finding_id FROM lines ORDER BY seq"
    )
    return {"lines": [dict(row) for row in rows]}


def line_close(store: Store, line_id: str) -> dict:
    with store.transaction():
        if store.get_line(line_id)["status"] == "closed":
            raise CrossCheckError(f"line {line_id} is already closed")
        store.conn.execute("UPDATE lines SET status = 'closed' WHERE line_id = ?", (line_id,))
    return {"line_id": line_id, "status": "closed"}


def insert_task(
    store: Store, now: datetime, *, line_id: str, question: str, decision_for: str,
    author: str | None = None,
) -> str:
    """Insert an open, unscheduled task; the caller holds the transaction."""
    task_id = new_id("task")
    store.conn.execute(
        "INSERT INTO tasks (task_id, line_id, question, decision_for, author, status,"
        " created_at) VALUES (?, ?, ?, ?, ?, 'open', ?)",
        (task_id, line_id, question, decision_for, author, format_utc(now)),
    )
    return task_id


def task_create(
    store: Store, now: datetime, *, line_id: str, question: str, decision_for: str,
    author: str | None,
) -> dict:
    require_text(question, "--question")
    require_text(decision_for, "--decision-for")
    author = (author or "").strip() or None
    with store.transaction():
        store.require_open_line(line_id)
        require_question_room(store, line_id)
        task_id = insert_task(
            store, now, line_id=line_id, question=question, decision_for=decision_for,
            author=author,
        )
    return {
        "task_id": task_id,
        "line_id": line_id,
        "question": question,
        "decision_for": decision_for,
        "author": author,
        "status": "open",
    }


def task_list(store: Store, line_id: str | None) -> dict:
    if line_id is None:
        rows = store.conn.execute("SELECT * FROM tasks ORDER BY seq")
    else:
        store.get_line(line_id)
        rows = store.conn.execute("SELECT * FROM tasks WHERE line_id = ? ORDER BY seq", (line_id,))
    return {"tasks": [_task_dict(row) for row in rows]}


def task_show(store: Store, task_id: str) -> dict:
    task = store.get_task(task_id)
    sources = store.conn.execute("SELECT * FROM sources WHERE task_id = ? ORDER BY seq", (task_id,))
    reports = store.conn.execute("SELECT * FROM reports WHERE task_id = ? ORDER BY seq", (task_id,))
    return {
        "task": _task_dict(task),
        "sources": [
            {
                "source_id": row["source_id"],
                "url": row["url"],
                "final_url": row["final_url"],
                "file_path": str(store.source_path(row["source_id"])),
                "sha256": row["sha256"],
                "truncated": bool(row["truncated"]),
                "redactions_count": row["redactions_count"],
                "fetched_at": row["fetched_at"],
            }
            for row in sources
        ],
        "reports": [
            {
                "report_id": row["report_id"],
                "author": row["author"],
                "status": row["status"],
                "changed": bool(row["changed"]),
                "report_path": str(store.report_path(row["report_id"])),
            }
            for row in reports
        ],
    }


def fetch(
    store: Store, now: datetime, *, task_id: str, url: str, allow_loopback: bool,
    max_bytes: int | None,
) -> dict:
    store.require_open_task(task_id)
    limit = max_bytes or store.max_source_bytes()
    response = fetcher.fetch(url, limit=limit, allow_loopback=allow_loopback)

    text, redactions = scrub(
        response.body.decode("utf-8", errors="replace"), truncated=response.truncated
    )
    if response.truncated:
        text += f"\n{TRUNCATED}\n"
    data = text.encode("utf-8")
    sha256 = hashlib.sha256(data).hexdigest()
    source_id = new_id("source")
    path = store.source_path(source_id)

    # The download ran without the write lock, so eligibility is checked again.
    with new_file(path, data), store.transaction():
        store.require_open_task(task_id)
        store.conn.execute(
            "INSERT INTO sources (source_id, task_id, url, final_url, sha256, truncated,"
            " redactions_count, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (source_id, task_id, url, response.final_url, sha256, response.truncated,
             redactions, format_utc(now)),
        )
    return {
        "source_id": source_id,
        "task_id": task_id,
        "url": url,
        "final_url": response.final_url,
        "file_path": str(path),
        "sha256": sha256,
        "truncated": response.truncated,
        "redactions_count": redactions,
    }


def report_submit(
    store: Store, now: datetime, *, task_id: str, data: dict, author: str | None,
    changed: bool,
) -> dict:
    report_id = new_id("report")
    path = store.report_path(report_id)
    created_at = format_utc(now)
    # The rendered file outlives the transaction only if the commit succeeds.
    with ExitStack() as files, store.transaction():
        task = store.require_open_task(task_id)
        effective_author = (author or "").strip() or (task["author"] or "").strip()
        if not effective_author:
            raise CrossCheckError("no author: pass --author or set one on the task")
        existing = store.conn.execute(
            "SELECT status FROM reports WHERE task_id = ? AND status != 'returned'", (task_id,)
        ).fetchone()
        if existing:
            raise CrossCheckError(f"task {task_id} already has a report that is {existing['status']}")

        sources = store.conn.execute(
            "SELECT source_id, final_url, sha256 FROM sources WHERE task_id = ?", (task_id,)
        ).fetchall()
        report = validate_report(
            data,
            {row["source_id"]: (store.source_path(row["source_id"]), row["sha256"])
             for row in sources},
        )
        markdown = render_markdown(
            report, report_id=report_id, task_id=task_id, author=effective_author,
            changed=changed, created_at=created_at,
            source_urls={row["source_id"]: row["final_url"] for row in sources},
        )
        store.conn.execute(
            "INSERT INTO reports (report_id, task_id, author, status, changed, body_json,"
            " created_at) VALUES (?, ?, ?, 'submitted', ?, ?, ?)",
            (report_id, task_id, effective_author, changed, json.dumps(report), created_at),
        )
        files.enter_context(new_file(path, markdown.encode("utf-8")))
    return {
        "report_id": report_id,
        "task_id": task_id,
        "author": effective_author,
        "status": "submitted",
        "changed": changed,
        "report_path": str(path),
    }
