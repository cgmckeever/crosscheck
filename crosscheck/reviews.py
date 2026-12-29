"""Epic 2 & E3.3: Source-Checker review, union-find source grouping, check-ins, and auto-pause."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import new_id, require_line, require_task
from crosscheck.errors import CrossCheckError
from crosscheck.notify import send_notification
from crosscheck.scheduler import (
    next_slot_after,
    resume_schedules_for_line_by_reason,
)

VALID_VERDICTS = frozenset({"holds", "overstated", "not_supported", "could_not_check"})
VALID_CHECKIN_ACTIONS = frozenset({"continue", "approve", "drop"})
VALID_CHECKIN_STATUSES = frozenset({"open", "resolved"})

_CONTINUE_RESET_KINDS = frozenset(
    {"limit_rounds", "limit_tokens", "empty_rounds", "escalation", "worker_failed"}
)


class OriginUnionFind:
    """Connected-component union-find grouping sources by shared final_url OR sha256."""

    def __init__(self, source_ids: list[str]) -> None:
        self._parent: dict[str, str] = {sid: sid for sid in source_ids}

    def find(self, sid: str) -> str:
        if sid not in self._parent:
            self._parent[sid] = sid
            return sid
        root = sid
        while self._parent[root] != root:
            root = self._parent[root]
        curr = sid
        while self._parent[curr] != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[rb] = ra


def build_line_origin_groups(conn: sqlite3.Connection, line_id: str) -> OriginUnionFind:
    """Build transitive origin groups over all sources in a line (same final_url OR sha256)."""
    rows = conn.execute(
        "SELECT source_id, final_url, sha256 FROM sources WHERE line_id = ? ORDER BY seq ASC",
        (line_id,),
    ).fetchall()
    uf = OriginUnionFind([r["source_id"] for r in rows])
    by_url: dict[str, str] = {}
    by_sha: dict[str, str] = {}
    for r in rows:
        sid = r["source_id"]
        furl = r["final_url"]
        sha = r["sha256"]
        if furl in by_url:
            uf.union(sid, by_url[furl])
        else:
            by_url[furl] = sid
        if sha in by_sha:
            uf.union(sid, by_sha[sha])
        else:
            by_sha[sha] = sid
    return uf


def create_checkin(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    kind: str,
    title: str,
    summary: str,
    now: datetime,
    task_id: str | None = None,
    report_id: str | None = None,
    schedule_id: str | None = None,
    commit: bool = False,
) -> str:
    checkin_id = new_id("chk")
    ts = format_timestamp(now)
    conn.execute(
        """
        INSERT INTO checkins (
            checkin_id, line_id, task_id, report_id, schedule_id,
            kind, status, title, summary, action, note, created_at, resolved_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, NULL, NULL, ?, NULL)
        """,
        (
            checkin_id,
            line_id,
            task_id,
            report_id,
            schedule_id,
            kind,
            title,
            summary,
            ts,
        ),
    )
    if commit:
        conn.commit()
    return checkin_id


def _check_unanswered_decision_autopause(
    conn: sqlite3.Connection,
    *,
    schedule_id: str,
    line_id: str,
    now: datetime,
    notify_cmd: str | None = None,
    notify_timeout: float = 5.0,
) -> bool:
    """E3.3: Pause active schedule if consecutive most-recent approved scheduled reports have open decision check-ins."""
    sched = conn.execute(
        "SELECT * FROM schedules WHERE schedule_id = ?",
        (schedule_id,),
    ).fetchone()
    if sched is None or sched["status"] != "active":
        return False

    pause_after = int(sched["pause_after"])
    # Consecutive most-recent approved scheduled reports for this schedule ordered by reports.seq DESC
    rep_rows = conn.execute(
        """
        SELECT r.report_id, r.next_task
        FROM reports r
        JOIN tasks t ON r.task_id = t.task_id
        WHERE t.schedule_id = ? AND r.status = 'approved'
        ORDER BY r.seq DESC
        """,
        (schedule_id,),
    ).fetchall()

    streak = 0
    for rep in rep_rows:
        if rep["next_task"].strip().lower() == "none needed":
            break
        open_dec = conn.execute(
            """
            SELECT checkin_id FROM checkins
            WHERE report_id = ? AND kind = 'decision' AND status = 'open'
            LIMIT 1
            """,
            (rep["report_id"],),
        ).fetchone()
        if open_dec is None:
            break
        streak += 1

    if streak < pause_after:
        return False

    ts = format_timestamp(now)
    conn.execute(
        """
        UPDATE schedules
        SET status = 'paused', pause_reason = 'unanswered_decisions', updated_at = ?
        WHERE schedule_id = ?
        """,
        (ts, schedule_id),
    )
    chk_id = create_checkin(
        conn,
        line_id=line_id,
        schedule_id=schedule_id,
        kind="unanswered_decisions",
        title=f"Schedule '{schedule_id}' auto-paused after {streak} unanswered decisions",
        summary=(
            f"Schedule '{schedule_id}' reached {streak} consecutive approved scheduled reports "
            f"with unresolved decision check-ins (pause_after={pause_after})."
        ),
        now=now,
        commit=False,
    )
    conn.commit()
    send_notification(
        conn,
        event="schedule_paused",
        now=now,
        line_id=line_id,
        title=f"Schedule paused: {schedule_id}",
        summary=f"Auto-paused after {streak} unanswered decision check-ins.",
        recommended_action="Review open decision check-ins and resume schedule.",
        reply_cmd=f"crosscheck checkin approve {chk_id} --action continue",
        notify_cmd=notify_cmd,
        notify_timeout=notify_timeout,
    )
    return True


def submit_review_data(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    reviewer: str,
    payload: Any,
    now: datetime,
    notify_cmd: str | None = None,
    notify_timeout: float = 5.0,
) -> dict[str, Any]:
    """Validate and submit an independent Source-Checker review for a task's submitted report."""
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise CrossCheckError("'--reviewer' must be a non-empty string.")
    clean_reviewer = reviewer.strip()

    task = require_task(conn, task_id)
    line_id = task["line_id"]

    report = conn.execute(
        "SELECT * FROM reports WHERE task_id = ? ORDER BY seq DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if report is None or report["status"] != "submitted":
        raise CrossCheckError(
            f"Task '{task_id}' has no submitted report awaiting review."
        )

    if clean_reviewer.lower() == report["author"].strip().lower():
        raise CrossCheckError(
            f"Independent review required: reviewer '{clean_reviewer}' cannot review "
            f"their own report (author '{report['author']}')."
        )

    if not isinstance(payload, dict):
        raise CrossCheckError("Review JSON must be an object.")

    findings = json.loads(report["findings_json"])
    finding_by_id: dict[str, dict[str, Any]] = {f["id"]: f for f in findings}

    checks_raw = payload.get("checks")
    if not isinstance(checks_raw, list):
        raise CrossCheckError("Review JSON: 'checks' must be a list.")

    seen_fids: set[str] = set()
    normalized_checks: list[dict[str, str]] = []
    for idx, c in enumerate(checks_raw):
        ctx = f"checks[{idx}]"
        if not isinstance(c, dict):
            raise CrossCheckError(f"{ctx} must be an object.")
        fid = c.get("finding_id")
        if not isinstance(fid, str) or not fid.strip():
            raise CrossCheckError(f"{ctx}: 'finding_id' must be a non-empty string.")
        fid = fid.strip()
        if fid in seen_fids:
            raise CrossCheckError(f"Duplicate finding_id '{fid}' in checks.")
        if fid not in finding_by_id:
            raise CrossCheckError(f"{ctx}: unknown finding_id '{fid}' not in report '{report['report_id']}'.")
        seen_fids.add(fid)

        verdict = c.get("verdict")
        if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
            raise CrossCheckError(
                f"{ctx}: 'verdict' must be one of: holds, overstated, not_supported, could_not_check."
            )
        note = c.get("note")
        if not isinstance(note, str):
            raise CrossCheckError(f"{ctx}: 'note' must be a string.")
        normalized_checks.append({"finding_id": fid, "verdict": verdict, "note": note})

    for f in findings:
        if f["load_bearing"] and f["id"] not in seen_fids:
            raise CrossCheckError(
                f"Load-bearing finding '{f['id']}' is missing from review 'checks'."
            )

    counter_search_note = payload.get("counter_search_note")
    if not isinstance(counter_search_note, str) or not counter_search_note.strip():
        raise CrossCheckError("Review JSON: 'counter_search_note' must be a non-empty string.")

    overall_note = payload.get("overall_note")
    if not isinstance(overall_note, str):
        raise CrossCheckError("Review JSON: 'overall_note' must be a string.")

    contradicts_raw = payload.get("contradicts_reports", [])
    if contradicts_raw is None:
        contradicts_raw = []
    if not isinstance(contradicts_raw, list) or not all(
        isinstance(x, str) and x.strip() for x in contradicts_raw
    ):
        raise CrossCheckError("Review JSON: 'contradicts_reports' must be a list of report IDs.")

    contradicts_clean: list[str] = []
    seen_contradicts: set[str] = set()
    for cid_raw in contradicts_raw:
        cid = cid_raw.strip()
        crow = conn.execute(
            "SELECT report_id, line_id, status FROM reports WHERE report_id = ?",
            (cid,),
        ).fetchone()
        if crow is None:
            raise CrossCheckError(f"contradicts_reports: unknown report_id '{cid}'.")
        if crow["line_id"] != line_id:
            raise CrossCheckError(
                f"contradicts_reports: report '{cid}' belongs to another line ('{crow['line_id']}')."
            )
        if crow["status"] != "approved":
            raise CrossCheckError(
                f"contradicts_reports: report '{cid}' is not approved (status='{crow['status']}')."
            )
        if cid not in seen_contradicts:
            seen_contradicts.add(cid)
            contradicts_clean.append(cid)

    # Determine outcome
    should_return = any(
        c["verdict"] == "not_supported"
        or (c["verdict"] == "overstated" and finding_by_id[c["finding_id"]]["load_bearing"])
        for c in normalized_checks
    )
    report_status = "returned" if should_return else "approved"
    needs_escalation = any(
        c["verdict"] == "could_not_check" and finding_by_id[c["finding_id"]]["load_bearing"]
        for c in normalized_checks
    )

    # Connected-component single-source warnings
    lb_sourced = [f for f in findings if f["load_bearing"] and f["mark"] == "sourced"]
    if lb_sourced:
        uf = build_line_origin_groups(conn, line_id)
        distinct_groups = {uf.find(f["source_id"]) for f in lb_sourced}
        if len(distinct_groups) < 2:
            single_source_warnings = [f["id"] for f in lb_sourced]
        else:
            single_source_warnings = []
    else:
        single_source_warnings = []

    review_id = new_id("rev")
    ts = format_timestamp(now)
    checkin_id: str | None = None

    cur = conn.execute(
        """
        INSERT INTO reviews (
            review_id, report_id, task_id, line_id, reviewer, report_status,
            needs_escalation, single_source_warnings_json, checks_json,
            counter_search_note, overall_note, contradicts_reports_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            review_id,
            report["report_id"],
            task_id,
            line_id,
            clean_reviewer,
            report_status,
            1 if needs_escalation else 0,
            json.dumps(single_source_warnings),
            json.dumps(normalized_checks),
            counter_search_note.strip(),
            overall_note,
            json.dumps(contradicts_clean),
            ts,
        ),
    )
    review_seq = cur.lastrowid

    if report_status == "approved":
        conn.execute(
            "UPDATE reports SET status = 'approved', approved_review_seq = ? WHERE report_id = ?",
            (review_seq, report["report_id"]),
        )
        conn.execute(
            "UPDATE tasks SET status = 'closed', closed_at = ? WHERE task_id = ?",
            (ts, task_id),
        )
        for cid in contradicts_clean:
            conn.execute(
                """
                INSERT OR IGNORE INTO report_contradictions (
                    line_id, report_id, contradicted_report_id, review_id, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (line_id, report["report_id"], cid, review_id, ts),
            )

        charter_row = conn.execute(
            "SELECT status FROM charters WHERE line_id = ?",
            (line_id,),
        ).fetchone()
        has_active_charter = charter_row is not None and charter_row["status"] == "active"

        if not has_active_charter:
            next_task_val = report["next_task"].strip()
            chk_kind = "decision" if next_task_val.lower() != "none needed" else "info"
            checkin_id = create_checkin(
                conn,
                line_id=line_id,
                task_id=task_id,
                report_id=report["report_id"],
                schedule_id=task["schedule_id"],
                kind=chk_kind,
                title=f"Report approved for task '{task_id}'",
                summary=f"Next task: {next_task_val}",
                now=now,
                commit=False,
            )
            conn.commit()
            if (
                bool(task["scheduled"])
                and task["schedule_id"] is not None
                and next_task_val.lower() != "none needed"
            ):
                _check_unanswered_decision_autopause(
                    conn,
                    schedule_id=task["schedule_id"],
                    line_id=line_id,
                    now=now,
                    notify_cmd=notify_cmd,
                    notify_timeout=notify_timeout,
                )
        else:
            conn.commit()
    else:
        conn.execute(
            "UPDATE reports SET status = 'returned' WHERE report_id = ?",
            (report["report_id"],),
        )
        conn.commit()

    return {
        "review_id": review_id,
        "report_id": report["report_id"],
        "report_status": report_status,
        "needs_escalation": needs_escalation,
        "single_source_warnings": single_source_warnings,
        "checkin_id": checkin_id,
    }


def submit_review_file(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    reviewer: str,
    review_json_path: str,
    now: datetime,
    notify_cmd: str | None = None,
    notify_timeout: float = 5.0,
) -> dict[str, Any]:
    path = Path(review_json_path)
    if not path.is_file():
        raise CrossCheckError(f"Review JSON file not found: '{review_json_path}'.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CrossCheckError(f"Failed to parse review JSON '{review_json_path}': {exc}") from exc
    return submit_review_data(
        conn,
        task_id=task_id,
        reviewer=reviewer,
        payload=data,
        now=now,
        notify_cmd=notify_cmd,
        notify_timeout=notify_timeout,
    )


def list_checkins(
    conn: sqlite3.Connection,
    *,
    line_id: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    if status is not None and status not in VALID_CHECKIN_STATUSES:
        raise CrossCheckError(f"Invalid checkin status '{status}': must be 'open' or 'resolved'.")
    clauses: list[str] = []
    params: list[Any] = []
    if line_id is not None:
        require_line(conn, line_id)
        clauses.append("line_id = ?")
        params.append(line_id)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM checkins {where} ORDER BY seq ASC",
        params,
    ).fetchall()
    return {
        "checkins": [
            {
                "checkin_id": r["checkin_id"],
                "line_id": r["line_id"],
                "task_id": r["task_id"],
                "report_id": r["report_id"],
                "schedule_id": r["schedule_id"],
                "kind": r["kind"],
                "status": r["status"],
                "title": r["title"],
                "summary": r["summary"],
                "action": r["action"],
                "note": r["note"],
            }
            for r in rows
        ]
    }


def approve_checkin(
    conn: sqlite3.Connection,
    *,
    checkin_id: str,
    action: str,
    now: datetime,
    note: str | None = None,
) -> dict[str, Any]:
    if action not in VALID_CHECKIN_ACTIONS:
        raise CrossCheckError(f"Invalid action '{action}': must be continue, approve, or drop.")

    chk = conn.execute(
        "SELECT * FROM checkins WHERE checkin_id = ?",
        (checkin_id,),
    ).fetchone()
    if chk is None:
        raise CrossCheckError(f"Unknown checkin_id: '{checkin_id}'.")
    if chk["status"] != "open":
        raise CrossCheckError(
            f"Check-in '{checkin_id}' is already '{chk['status']}'."
        )

    ts = format_timestamp(now)
    line_id = chk["line_id"]
    kind = chk["kind"]

    conn.execute(
        """
        UPDATE checkins
        SET status = 'resolved', action = ?, note = ?, resolved_at = ?
        WHERE checkin_id = ?
        """,
        (action, note, ts, checkin_id),
    )

    if kind in _CONTINUE_RESET_KINDS and action == "continue":
        conn.execute(
            """
            UPDATE charters
            SET rounds_since_checkin = 0,
                output_tokens_since_checkin = 0,
                empty_rounds_streak = 0,
                token_limit_tripped = 0,
                updated_at = ?
            WHERE line_id = ?
            """,
            (ts, line_id),
        )
        conn.execute(
            "UPDATE lines SET status = 'open', updated_at = ? WHERE line_id = ?",
            (ts, line_id),
        )
        resume_schedules_for_line_by_reason(
            conn, line_id=line_id, now=now, reason="line_paused_or_limit"
        )
    elif kind == "unanswered_decisions" and action == "continue":
        sched_id = chk["schedule_id"]
        if sched_id is not None:
            sched = conn.execute(
                "SELECT * FROM schedules WHERE schedule_id = ?",
                (sched_id,),
            ).fetchone()
            if (
                sched is not None
                and sched["status"] == "paused"
                and sched["pause_reason"] == "unanswered_decisions"
            ):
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
                    (due_str, ts, sched_id),
                )
    elif kind == "fork_approval" and action == "approve":
        conn.execute(
            """
            UPDATE lines SET status = 'open', updated_at = ?
            WHERE line_id = ? AND status = 'pending_approval'
            """,
            (ts, line_id),
        )
    elif kind == "fork_approval" and action == "drop":
        conn.execute(
            """
            UPDATE lines SET status = 'stopped', updated_at = ?
            WHERE line_id = ? AND status = 'pending_approval'
            """,
            (ts, line_id),
        )

    conn.commit()
    line_row = require_line(conn, line_id)
    return {
        "checkin_id": checkin_id,
        "line_id": line_id,
        "status": "resolved",
        "action": action,
        "line_status": line_row["status"],
    }
