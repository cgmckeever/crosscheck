"""Epic 4.2 & 4.3: Decision engine, provenance guard, round/token/empty brakes, fork_line, and brief emitter."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import new_id, reports_dir_for, require_line
from crosscheck.errors import CrossCheckError
from crosscheck.lines import create_line, create_task
from crosscheck.metrics import get_metrics
from crosscheck.notify import DEFAULT_NOTIFY_TIMEOUT, send_notification
from crosscheck.reviews import create_checkin
from crosscheck.scheduler import pause_active_schedules_for_line

VALID_DECISION_ACTIONS = frozenset(
    {"follow_up", "fork_line", "synthesize", "emit_report", "escalate", "stop"}
)
_CREATING_ACTIONS = frozenset({"follow_up", "fork_line", "synthesize"})


def _require_non_empty_str(obj: dict[str, Any], key: str) -> str:
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        raise CrossCheckError(f"Decision '{key}' must be a non-empty string.")
    return val.strip()


def _write_brief(
    conn: sqlite3.Connection,
    *,
    root: Path,
    line_row: sqlite3.Row,
    title: str,
    now: datetime,
) -> Path:
    line_id = line_row["line_id"]
    rep_rows = conn.execute(
        "SELECT * FROM reports WHERE line_id = ? AND status = 'approved' ORDER BY seq ASC",
        (line_id,),
    ).fetchall()

    findings: list[dict[str, Any]] = []
    unknowns: list[str] = []
    for rep in rep_rows:
        for f in json.loads(rep["findings_json"]):
            entry = dict(f)
            entry["report_id"] = rep["report_id"]
            findings.append(entry)
        for u in json.loads(rep["not_found_json"]):
            unknowns.append(u)

    synth_rows = conn.execute(
        "SELECT unknowns_json FROM syntheses WHERE line_id = ? ORDER BY seq ASC",
        (line_id,),
    ).fetchall()
    for sr in synth_rows:
        for u in json.loads(sr["unknowns_json"]):
            unknowns.append(u)

    src_rows = conn.execute(
        """
        SELECT source_id, url, final_url, file_path, sha256,
               truncated, redactions_count, fetched_at
        FROM sources
        WHERE line_id = ?
        ORDER BY seq ASC
        """,
        (line_id,),
    ).fetchall()
    sources = [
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
    ]

    fork_rows = conn.execute(
        """
        SELECT line_id, title, goal, status, parent_report_id, parent_finding_id
        FROM lines
        WHERE parent_line_id = ?
        ORDER BY seq ASC
        """,
        (line_id,),
    ).fetchall()
    forked_lines = [
        {
            "line_id": f["line_id"],
            "title": f["title"],
            "goal": f["goal"],
            "status": f["status"],
            "parent_report_id": f["parent_report_id"],
            "parent_finding_id": f["parent_finding_id"],
        }
        for f in fork_rows
    ]

    metrics_data = get_metrics(conn, line_id=line_id)

    brief_json_obj = {
        "line_id": line_id,
        "title": title,
        "findings": findings,
        "sources": sources,
        "unknowns": unknowns,
        "forked_lines": forked_lines,
        "metrics": metrics_data,
    }

    md_lines: list[str] = [
        f"# Research Brief: {title}",
        "",
        f"- **Line ID:** `{line_id}`",
        f"- **Goal:** {line_row['goal']}",
        f"- **Generated:** `{format_timestamp(now)}`",
        "",
        "## Verified Findings",
        "",
    ]
    if findings:
        for f in findings:
            md_lines.append(
                f"- **[{f['mark']}]** (`{f['report_id']}` / `{f['id']}`): {f['claim']}"
            )
    else:
        md_lines.append("- *(none)*")

    md_lines.extend(["", "## Sources", ""])
    if sources:
        for s in sources:
            md_lines.append(f"- `{s['source_id']}` — {s['final_url']} (`sha256:{s['sha256'][:12]}...`)")
    else:
        md_lines.append("- *(none)*")

    md_lines.extend(["", "## Unknowns", ""])
    if unknowns:
        for u in unknowns:
            md_lines.append(f"- {u}")
    else:
        md_lines.append("- *(none)*")

    md_lines.extend(["", "## Forked Lines", ""])
    if forked_lines:
        for fl in forked_lines:
            md_lines.append(f"- `{fl['line_id']}` ({fl['status']}): {fl['title']}")
    else:
        md_lines.append("- *(none)*")

    md_lines.extend(
        [
            "",
            "## Metrics",
            "",
            f"- **Approved reports:** {metrics_data['totals']['reports_approved']}",
            f"- **Rounds:** {metrics_data['totals']['rounds']}",
            f"- **Tokens out:** {metrics_data['totals']['tokens_out']}",
            f"- **Duration (ms):** {metrics_data['totals']['duration_ms']}",
            "",
        ]
    )

    reports_dir = reports_dir_for(root)
    reports_dir.mkdir(parents=True, exist_ok=True)
    md_path = (reports_dir / f"{line_id}-brief.md").resolve()
    json_path = (reports_dir / f"{line_id}-brief.json").resolve()

    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    json_path.write_text(json.dumps(brief_json_obj, indent=2, sort_keys=True), encoding="utf-8")
    return md_path


def execute_decision(
    conn: sqlite3.Connection,
    *,
    root: Path,
    line_id: str,
    payload: Any,
    now: datetime,
    notify_cmd: str | None = None,
    notify_timeout: float = DEFAULT_NOTIFY_TIMEOUT,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Execute a charter-governed decision following exact PRD E4.2 & E4.3 sequencing.

    Returns (public_result_dict, internal_meta_dict).
    """
    # Step 1: Line must be open and charter must be active.
    line = require_line(conn, line_id)
    if line["status"] != "open":
        raise CrossCheckError(
            f"Cannot decide on line '{line_id}': line status is '{line['status']}' (must be 'open')."
        )
    charter_row = conn.execute(
        "SELECT * FROM charters WHERE line_id = ?",
        (line_id,),
    ).fetchone()
    if charter_row is None or charter_row["status"] != "active":
        st = charter_row["status"] if charter_row else "none"
        raise CrossCheckError(
            f"Cannot decide on line '{line_id}': charter status is '{st}' (must be 'active')."
        )
    charter_cfg = json.loads(charter_row["charter_json"])
    rule_ids = {r["id"] for r in charter_cfg["follow_up_rules"]}

    # Step 2: Validate schema and provenance (exit 1 on any violation, zero DB change).
    if not isinstance(payload, dict):
        raise CrossCheckError("Decision JSON must be an object.")

    action = payload.get("action")
    if not isinstance(action, str) or action not in VALID_DECISION_ACTIONS:
        raise CrossCheckError(
            f"Decision 'action' must be one of: {', '.join(sorted(VALID_DECISION_ACTIONS))}."
        )

    rule_id = payload.get("rule_id")
    if not isinstance(rule_id, str):
        raise CrossCheckError("Decision 'rule_id' must be a string.")
    rule_id = rule_id.strip()

    source_report_id = payload.get("source_report_id")
    if source_report_id is not None:
        if not isinstance(source_report_id, str) or not source_report_id.strip():
            raise CrossCheckError("Decision 'source_report_id' must be a non-empty string or null.")
        source_report_id = source_report_id.strip()

    rationale = _require_non_empty_str(payload, "rationale")

    found_new = payload.get("found_new", True)
    if not isinstance(found_new, bool):
        raise CrossCheckError("Decision 'found_new' must be a boolean.")

    # Action-specific field validation
    question: str | None = None
    decision_for: str | None = None
    fork_title: str | None = None
    fork_goal: str | None = None
    parent_finding_id: str | None = None
    brief_title: str | None = None
    reason: str | None = None

    if action == "follow_up":
        question = _require_non_empty_str(payload, "question")
        decision_for = _require_non_empty_str(payload, "decision_for")
    elif action == "fork_line":
        fork_title = _require_non_empty_str(payload, "fork_title")
        fork_goal = _require_non_empty_str(payload, "fork_goal")
        pfid = payload.get("parent_finding_id")
        if pfid is not None:
            if not isinstance(pfid, str) or not pfid.strip():
                raise CrossCheckError("Decision 'parent_finding_id' must be a non-empty string or null.")
            parent_finding_id = pfid.strip()
    elif action == "synthesize":
        q_raw = payload.get("question")
        if q_raw is not None and (not isinstance(q_raw, str) or not q_raw.strip()):
            raise CrossCheckError("Decision 'question' must be a non-empty string when provided.")
        question = q_raw.strip() if isinstance(q_raw, str) else "Synthesize approved reports"
        df_raw = payload.get("decision_for")
        if df_raw is not None and (not isinstance(df_raw, str) or not df_raw.strip()):
            raise CrossCheckError("Decision 'decision_for' must be a non-empty string when provided.")
        decision_for = df_raw.strip() if isinstance(df_raw, str) else line["goal"]
    elif action == "emit_report":
        t_raw = payload.get("title")
        if t_raw is not None and (not isinstance(t_raw, str) or not t_raw.strip()):
            raise CrossCheckError("Decision 'title' must be a non-empty string when provided.")
        brief_title = t_raw.strip() if isinstance(t_raw, str) else line["title"]
    elif action in ("escalate", "stop"):
        reason = _require_non_empty_str(payload, "reason")

    # Provenance checks
    approved_count = conn.execute(
        "SELECT COUNT(*) AS cnt FROM reports WHERE line_id = ? AND status = 'approved'",
        (line_id,),
    ).fetchone()["cnt"]

    source_report: sqlite3.Row | None = None

    def load_and_verify_approved_report(rid: str | None) -> sqlite3.Row:
        if rid is None:
            raise CrossCheckError(f"Decision '{action}' requires an approved 'source_report_id'.")
        rrow = conn.execute(
            "SELECT * FROM reports WHERE report_id = ?",
            (rid,),
        ).fetchone()
        if rrow is None:
            raise CrossCheckError(f"Decision provenance error: unknown report_id '{rid}'.")
        if rrow["line_id"] != line_id:
            raise CrossCheckError(
                f"Decision provenance error: report '{rid}' belongs to line '{rrow['line_id']}', not '{line_id}'."
            )
        if rrow["status"] != "approved":
            raise CrossCheckError(
                f"Decision provenance error: report '{rid}' is not approved (status='{rrow['status']}')."
            )
        return rrow

    if action == "follow_up":
        if approved_count == 0 and rule_id == "goal" and source_report_id is None:
            source_report = None
        else:
            if rule_id not in rule_ids:
                raise CrossCheckError(
                    f"Decision provenance error: rule_id '{rule_id}' not found in active charter follow_up_rules."
                )
            source_report = load_and_verify_approved_report(source_report_id)
    elif action == "fork_line":
        if rule_id not in rule_ids:
            raise CrossCheckError(
                f"Decision provenance error: rule_id '{rule_id}' not found in active charter follow_up_rules."
            )
        source_report = load_and_verify_approved_report(source_report_id)
    elif action in ("synthesize", "emit_report"):
        source_report = load_and_verify_approved_report(source_report_id)
    elif action in ("escalate", "stop"):
        if source_report_id is not None:
            source_report = load_and_verify_approved_report(source_report_id)

    # Step 3: Determine whether this decision completes an uncounted round.
    is_new_round = (
        source_report is not None
        and bool(source_report["changed"])
        and not bool(source_report["round_counted"])
    )

    ts = format_timestamp(now)
    decision_id = new_id("dec")
    rounds_since = int(charter_row["rounds_since_checkin"])
    output_tokens_since = int(charter_row["output_tokens_since_checkin"])
    empty_streak = int(charter_row["empty_rounds_streak"])
    token_tripped = bool(charter_row["token_limit_tripped"])

    notifications_to_send: list[dict[str, Any]] = []

    try:
        # Step 4: Count round and check two_empty_rounds brake.
        if is_new_round:
            conn.execute(
                "UPDATE reports SET round_counted = 1 WHERE report_id = ?",
                (source_report_id,),
            )
            if not found_new:
                empty_streak += 1
                if empty_streak >= 2:
                    conn.execute(
                        """
                        UPDATE charters
                        SET empty_rounds_streak = ?, updated_at = ?
                        WHERE line_id = ?
                        """,
                        (empty_streak, ts, line_id),
                    )
                    conn.execute(
                        "UPDATE lines SET status = 'stopped', updated_at = ? WHERE line_id = ?",
                        (ts, line_id),
                    )
                    pause_active_schedules_for_line(
                        conn, line_id=line_id, now=now, reason="line_paused_or_limit"
                    )
                    chk_id = create_checkin(
                        conn,
                        line_id=line_id,
                        report_id=source_report_id,
                        kind="empty_rounds",
                        title=f"Line '{line_id}' stopped after {empty_streak} empty rounds",
                        summary="Two consecutive rounds produced no new findings.",
                        now=now,
                        commit=False,
                    )
                    conn.execute(
                        """
                        INSERT INTO decisions (
                            decision_id, line_id, action, rule_id, source_report_id,
                            rationale, found_new, payload_json, stop_reason,
                            created_task_id, forked_line_id, report_path, checkin_id, created_at
                        ) VALUES (?, ?, 'stop', ?, ?, ?, 0, ?, 'two_empty_rounds', NULL, NULL, NULL, ?, ?)
                        """,
                        (
                            decision_id,
                            line_id,
                            rule_id,
                            source_report_id,
                            rationale,
                            json.dumps(payload, sort_keys=True),
                            chk_id,
                            ts,
                        ),
                    )
                    conn.commit()
                    sent = send_notification(
                        conn,
                        event="line_stopped",
                        now=now,
                        line_id=line_id,
                        report_id=source_report_id,
                        title=f"Line stopped: {line['title']}",
                        summary="Stopped after two consecutive empty rounds.",
                        recommended_action="Review findings or continue line.",
                        reply_cmd=f"crosscheck checkin approve {chk_id} --action continue",
                        notify_cmd=notify_cmd,
                        notify_timeout=notify_timeout,
                    )
                    return (
                        {
                            "decision_id": decision_id,
                            "action": "stop",
                            "stop_reason": "two_empty_rounds",
                            "created_task_id": None,
                            "forked_line_id": None,
                            "fork_status": None,
                            "report_path": None,
                            "checkin_id": chk_id,
                            "line_status": "stopped",
                        },
                        {"is_new_round": True, "notifications_sent": 1 if sent else 0},
                    )
            else:
                empty_streak = 0

            rounds_since += 1
            conn.execute(
                """
                UPDATE charters
                SET rounds_since_checkin = ?, empty_rounds_streak = ?, updated_at = ?
                WHERE line_id = ?
                """,
                (rounds_since, empty_streak, ts, line_id),
            )

        # Step 5: Brakes for creating actions (follow_up, fork_line, synthesize).
        if action in _CREATING_ACTIONS:
            max_out = int(charter_cfg["max_output_tokens"])
            max_rounds = int(charter_cfg["max_rounds"])
            max_open = int(charter_cfg["max_open_questions"])

            if output_tokens_since >= max_out or token_tripped:
                conn.execute(
                    "UPDATE charters SET token_limit_tripped = 1, updated_at = ? WHERE line_id = ?",
                    (ts, line_id),
                )
                conn.execute(
                    "UPDATE lines SET status = 'paused', updated_at = ? WHERE line_id = ?",
                    (ts, line_id),
                )
                pause_active_schedules_for_line(
                    conn, line_id=line_id, now=now, reason="line_paused_or_limit"
                )
                chk_id = create_checkin(
                    conn,
                    line_id=line_id,
                    report_id=source_report_id,
                    kind="limit_tokens",
                    title=f"Token limit reached on line '{line_id}'",
                    summary=f"Cumulative output tokens ({output_tokens_since}) reached cap ({max_out}).",
                    now=now,
                    commit=False,
                )
                conn.execute(
                    """
                    INSERT INTO decisions (
                        decision_id, line_id, action, rule_id, source_report_id,
                        rationale, found_new, payload_json, stop_reason,
                        created_task_id, forked_line_id, report_path, checkin_id, created_at
                    ) VALUES (?, ?, 'escalate', ?, ?, ?, ?, ?, 'limit_tokens', NULL, NULL, NULL, ?, ?)
                    """,
                    (
                        decision_id,
                        line_id,
                        rule_id,
                        source_report_id,
                        rationale,
                        1 if found_new else 0,
                        json.dumps(payload, sort_keys=True),
                        chk_id,
                        ts,
                    ),
                )
                conn.commit()
                sent = send_notification(
                    conn,
                    event="checkin_needed",
                    now=now,
                    line_id=line_id,
                    report_id=source_report_id,
                    title=f"Check-in needed: token limit on {line['title']}",
                    summary=f"Reached output token cap ({output_tokens_since}/{max_out}).",
                    recommended_action="Approve continue to reset budget.",
                    reply_cmd=f"crosscheck checkin approve {chk_id} --action continue",
                    notify_cmd=notify_cmd,
                    notify_timeout=notify_timeout,
                )
                return (
                    {
                        "decision_id": decision_id,
                        "action": "escalate",
                        "stop_reason": "limit_tokens",
                        "created_task_id": None,
                        "forked_line_id": None,
                        "fork_status": None,
                        "report_path": None,
                        "checkin_id": chk_id,
                        "line_status": "paused",
                    },
                    {"is_new_round": is_new_round, "notifications_sent": 1 if sent else 0},
                )

            if rounds_since >= max_rounds:
                conn.execute(
                    "UPDATE lines SET status = 'paused', updated_at = ? WHERE line_id = ?",
                    (ts, line_id),
                )
                pause_active_schedules_for_line(
                    conn, line_id=line_id, now=now, reason="line_paused_or_limit"
                )
                chk_id = create_checkin(
                    conn,
                    line_id=line_id,
                    report_id=source_report_id,
                    kind="limit_rounds",
                    title=f"Round limit reached on line '{line_id}'",
                    summary=f"Completed {rounds_since} round(s) since last check-in (cap: {max_rounds}).",
                    now=now,
                    commit=False,
                )
                conn.execute(
                    """
                    INSERT INTO decisions (
                        decision_id, line_id, action, rule_id, source_report_id,
                        rationale, found_new, payload_json, stop_reason,
                        created_task_id, forked_line_id, report_path, checkin_id, created_at
                    ) VALUES (?, ?, 'escalate', ?, ?, ?, ?, ?, 'limit_rounds', NULL, NULL, NULL, ?, ?)
                    """,
                    (
                        decision_id,
                        line_id,
                        rule_id,
                        source_report_id,
                        rationale,
                        1 if found_new else 0,
                        json.dumps(payload, sort_keys=True),
                        chk_id,
                        ts,
                    ),
                )
                conn.commit()
                sent = send_notification(
                    conn,
                    event="checkin_needed",
                    now=now,
                    line_id=line_id,
                    report_id=source_report_id,
                    title=f"Check-in needed: round limit on {line['title']}",
                    summary=f"Completed {rounds_since}/{max_rounds} rounds since check-in.",
                    recommended_action="Approve continue to allow more rounds.",
                    reply_cmd=f"crosscheck checkin approve {chk_id} --action continue",
                    notify_cmd=notify_cmd,
                    notify_timeout=notify_timeout,
                )
                return (
                    {
                        "decision_id": decision_id,
                        "action": "escalate",
                        "stop_reason": "limit_rounds",
                        "created_task_id": None,
                        "forked_line_id": None,
                        "fork_status": None,
                        "report_path": None,
                        "checkin_id": chk_id,
                        "line_status": "paused",
                    },
                    {"is_new_round": is_new_round, "notifications_sent": 1 if sent else 0},
                )

            if action in ("follow_up", "synthesize"):
                open_tasks = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM tasks WHERE line_id = ? AND status = 'open'",
                    (line_id,),
                ).fetchone()["cnt"]
                if open_tasks >= max_open:
                    raise CrossCheckError(
                        f"limit_open_questions: line '{line_id}' already has {open_tasks} open task(s) "
                        f"(cap: {max_open})."
                    )

        # Step 6: Apply action from exact E4.2 table.
        stop_reason: str | None = None
        created_task_id: str | None = None
        forked_line_id: str | None = None
        fork_status: str | None = None
        report_path_str: str | None = None
        checkin_id: str | None = None
        final_line_status = "open"

        if action == "follow_up":
            assert question is not None and decision_for is not None
            task_res = create_task(
                conn,
                line_id=line_id,
                question=question,
                decision_for=decision_for,
                now=now,
                check_charter_cap=False,
                commit=False,
            )
            created_task_id = task_res["task_id"]

        elif action == "synthesize":
            assert question is not None and decision_for is not None
            task_res = create_task(
                conn,
                line_id=line_id,
                question=question,
                decision_for=decision_for,
                now=now,
                check_charter_cap=False,
                commit=False,
            )
            created_task_id = task_res["task_id"]

        elif action == "fork_line":
            assert fork_title is not None and fork_goal is not None
            child = create_line(
                conn,
                title=fork_title,
                goal=fork_goal,
                now=now,
                status="pending_approval",
                parent_line_id=line_id,
                parent_report_id=source_report_id,
                parent_finding_id=parent_finding_id,
                commit=False,
            )
            forked_line_id = child["line_id"]
            fork_status = "pending_approval"
            stop_reason = "forked"
            checkin_id = create_checkin(
                conn,
                line_id=forked_line_id,
                report_id=source_report_id,
                kind="fork_approval",
                title=f"Approve forked line: {fork_title}",
                summary=f"Forked from '{line_id}' via rule '{rule_id}': {rationale}",
                now=now,
                commit=False,
            )
            notifications_to_send.append(
                {
                    "event": "line_forked",
                    "line_id": forked_line_id,
                    "report_id": source_report_id,
                    "parent_line_id": line_id,
                    "title": f"Fork proposed: {fork_title}",
                    "summary": rationale,
                    "recommended_action": "Approve or drop the proposed child line.",
                    "reply_cmd": f"crosscheck checkin approve {checkin_id} --action approve",
                }
            )

        elif action == "emit_report":
            assert brief_title is not None
            final_line_status = "closed"
            stop_reason = "finished"
            conn.execute(
                "UPDATE lines SET status = 'closed', updated_at = ? WHERE line_id = ?",
                (ts, line_id),
            )
            md_path = _write_brief(
                conn, root=root, line_row=line, title=brief_title, now=now
            )
            report_path_str = str(md_path)
            notifications_to_send.append(
                {
                    "event": "report_ready",
                    "line_id": line_id,
                    "report_id": source_report_id,
                    "parent_line_id": line["parent_line_id"],
                    "title": f"Research brief ready: {brief_title}",
                    "summary": f"Brief written to {report_path_str}",
                    "recommended_action": "Read the verified brief.",
                    "reply_cmd": f"crosscheck status --line {line_id}",
                }
            )
            notifications_to_send.append(
                {
                    "event": "line_finished",
                    "line_id": line_id,
                    "report_id": source_report_id,
                    "parent_line_id": line["parent_line_id"],
                    "title": f"Line finished: {brief_title}",
                    "summary": rationale,
                    "recommended_action": "No further action required.",
                    "reply_cmd": f"crosscheck metrics --line {line_id}",
                }
            )

        elif action == "escalate":
            assert reason is not None
            final_line_status = "paused"
            stop_reason = "escalated"
            conn.execute(
                "UPDATE lines SET status = 'paused', updated_at = ? WHERE line_id = ?",
                (ts, line_id),
            )
            pause_active_schedules_for_line(
                conn, line_id=line_id, now=now, reason="line_paused_or_limit"
            )
            checkin_id = create_checkin(
                conn,
                line_id=line_id,
                report_id=source_report_id,
                kind="escalation",
                title=f"Escalation on line '{line['title']}'",
                summary=reason,
                now=now,
                commit=False,
            )
            notifications_to_send.append(
                {
                    "event": "checkin_needed",
                    "line_id": line_id,
                    "report_id": source_report_id,
                    "parent_line_id": line["parent_line_id"],
                    "title": f"Escalation: {line['title']}",
                    "summary": reason,
                    "recommended_action": "Review escalation and approve continue if ready.",
                    "reply_cmd": f"crosscheck checkin approve {checkin_id} --action continue",
                }
            )

        elif action == "stop":
            assert reason is not None
            final_line_status = "stopped"
            stop_reason = "stopped"
            conn.execute(
                "UPDATE lines SET status = 'stopped', updated_at = ? WHERE line_id = ?",
                (ts, line_id),
            )
            pause_active_schedules_for_line(
                conn, line_id=line_id, now=now, reason="line_paused_or_limit"
            )
            checkin_id = create_checkin(
                conn,
                line_id=line_id,
                report_id=source_report_id,
                kind="info",
                title=f"Line stopped: {line['title']}",
                summary=reason,
                now=now,
                commit=False,
            )
            notifications_to_send.append(
                {
                    "event": "line_stopped",
                    "line_id": line_id,
                    "report_id": source_report_id,
                    "parent_line_id": line["parent_line_id"],
                    "title": f"Line stopped: {line['title']}",
                    "summary": reason,
                    "recommended_action": "Inspect findings and close or archive.",
                    "reply_cmd": f"crosscheck status --line {line_id}",
                }
            )

        conn.execute(
            """
            INSERT INTO decisions (
                decision_id, line_id, action, rule_id, source_report_id,
                rationale, found_new, payload_json, stop_reason,
                created_task_id, forked_line_id, report_path, checkin_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                decision_id,
                line_id,
                action,
                rule_id,
                source_report_id,
                rationale,
                1 if found_new else 0,
                json.dumps(payload, sort_keys=True),
                stop_reason,
                created_task_id,
                forked_line_id,
                report_path_str,
                checkin_id,
                ts,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    notifs_sent = 0
    for n in notifications_to_send:
        if send_notification(
            conn,
            event=n["event"],
            now=now,
            line_id=n["line_id"],
            report_id=n.get("report_id"),
            parent_line_id=n.get("parent_line_id"),
            title=n["title"],
            summary=n["summary"],
            recommended_action=n["recommended_action"],
            reply_cmd=n["reply_cmd"],
            notify_cmd=notify_cmd,
            notify_timeout=notify_timeout,
        ):
            notifs_sent += 1

    return (
        {
            "decision_id": decision_id,
            "action": action,
            "stop_reason": stop_reason,
            "created_task_id": created_task_id,
            "forked_line_id": forked_line_id,
            "fork_status": fork_status,
            "report_path": report_path_str,
            "checkin_id": checkin_id,
            "line_status": final_line_status,
        },
        {"is_new_round": is_new_round, "notifications_sent": notifs_sent},
    )


def decide_file(
    conn: sqlite3.Connection,
    *,
    root: Path,
    line_id: str,
    decision_json_path: str,
    now: datetime,
    notify_cmd: str | None = None,
    notify_timeout: float = DEFAULT_NOTIFY_TIMEOUT,
) -> dict[str, Any]:
    path = Path(decision_json_path)
    if not path.is_file():
        raise CrossCheckError(f"Decision JSON file not found: '{decision_json_path}'.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CrossCheckError(f"Failed to parse decision JSON '{decision_json_path}': {exc}") from exc
    result, _meta = execute_decision(
        conn,
        root=root,
        line_id=line_id,
        payload=data,
        now=now,
        notify_cmd=notify_cmd,
        notify_timeout=notify_timeout,
    )
    return result
