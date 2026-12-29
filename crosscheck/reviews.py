"""Independent Source-Checker review of submitted reports."""

import json
from datetime import datetime

from .checkins import open_checkin, pause_if_unanswered
from .clock import format_utc
from .errors import CrossCheckError
from .evidence import origin_groups
from .notify import notify
from .schema import choice, load_json_object, objects, strings, text
from .store import Store, new_id

VERDICTS = ("holds", "overstated", "not_supported", "could_not_check")


def normalize_identity(name: str) -> str:
    return name.strip().lower()


def validate_review(data: dict, findings: list[dict]) -> dict:
    """Check a review against the report's findings; keep only recognized fields."""
    known = {finding["id"] for finding in findings}
    checks: dict[str, dict] = {}
    for position, raw in enumerate(objects(data, "checks", "review"), start=1):
        finding_id = text(raw, "finding_id", f"check #{position}")
        where = f"check of {finding_id}"
        if finding_id not in known:
            raise CrossCheckError(f"{where}: the report has no such finding")
        if finding_id in checks:
            raise CrossCheckError(f"{where}: appears more than once")
        checks[finding_id] = {
            "finding_id": finding_id,
            "verdict": choice(raw, "verdict", VERDICTS, where),
            "note": _string(raw, "note", where),
        }
    missing = [f["id"] for f in findings if f["load_bearing"] and f["id"] not in checks]
    if missing:
        raise CrossCheckError(f"review: load-bearing findings not checked: {', '.join(missing)}")
    contradicts = []
    if "contradicts_reports" in data:
        contradicts = list(dict.fromkeys(strings(data, "contradicts_reports", "review")))
    return {
        "checks": list(checks.values()),
        "counter_search_note": text(data, "counter_search_note", "review"),
        "overall_note": _string(data, "overall_note", "review"),
        "contradicts_reports": contradicts,
    }


def _string(obj: dict, key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str):
        raise CrossCheckError(f"{where}: `{key}` must be a string")
    return value


def _single_source_warnings(findings: list[dict], origins: dict[str, str]) -> list[str]:
    cited = [f for f in findings if f["load_bearing"] and f["mark"] == "sourced"]
    if len({origins[finding["source_id"]] for finding in cited}) >= 2:
        return []
    return [finding["id"] for finding in cited]


def review_submit(
    store: Store, now: datetime, *, task_id: str, reviewer: str, review_file: str,
) -> dict:
    data = load_json_object(review_file)
    reviewer = reviewer.strip()
    if not reviewer:
        raise CrossCheckError("--reviewer must not be empty")
    review_id = new_id("review")
    with store.transaction():
        task = store.get_task(task_id)
        line_id = task["line_id"]
        row = store.conn.execute(
            "SELECT * FROM reports WHERE task_id = ? AND status = 'submitted'"
            " ORDER BY seq DESC LIMIT 1", (task_id,)
        ).fetchone()
        if row is None:
            raise CrossCheckError(f"task {task_id} has no submitted report to review")
        if normalize_identity(reviewer) == normalize_identity(row["author"]):
            raise CrossCheckError(f"{reviewer} wrote this report and cannot review it")

        report = json.loads(row["body_json"])
        findings = report["findings"]
        review = validate_review(data, findings)
        for other in review["contradicts_reports"]:
            if not store.conn.execute(
                "SELECT 1 FROM reports JOIN tasks USING (task_id) WHERE report_id = ?"
                " AND line_id = ? AND reports.status = 'approved'", (other, line_id)
            ).fetchone():
                raise CrossCheckError(
                    f"review: contradicts_reports: {other} is not an approved report in this line"
                )

        verdicts = {check["finding_id"]: check["verdict"] for check in review["checks"]}
        load_bearing = {verdicts[f["id"]] for f in findings if f["load_bearing"]}
        returned = "not_supported" in verdicts.values() or "overstated" in load_bearing
        status = "returned" if returned else "approved"
        needs_escalation = "could_not_check" in load_bearing
        warnings = _single_source_warnings(findings, origin_groups(store.conn, line_id))

        store.conn.execute(
            "INSERT INTO reviews (review_id, report_id, reviewer, report_status,"
            " needs_escalation, single_source_warnings_json, body_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (review_id, row["report_id"], reviewer, status, needs_escalation,
             json.dumps(warnings), json.dumps(review), format_utc(now)),
        )
        store.conn.execute(
            "UPDATE reports SET status = ? WHERE report_id = ?", (status, row["report_id"])
        )
        checkin_id = paused = None
        if status == "approved":
            store.conn.execute("UPDATE tasks SET status = 'closed' WHERE task_id = ?", (task_id,))
            chartered = store.conn.execute(
                "SELECT 1 FROM charters WHERE line_id = ? AND status = 'active'", (line_id,)
            ).fetchone()
            if not chartered:
                next_task = report["next_task"].strip()
                done = next_task.lower() == "none needed"
                checkin_id = open_checkin(
                    store, now, line_id=line_id, task_id=task_id, report_id=row["report_id"],
                    schedule_id=task["schedule_id"], kind="info" if done else "decision",
                    title=f"Report approved: {report['question']}" if done
                    else f"Decide next task: {next_task}",
                    summary=report["answer"],
                )
                if task["schedule_id"] and not done:
                    paused = pause_if_unanswered(
                        store, now, schedule_id=task["schedule_id"], task_id=task_id,
                        report_id=row["report_id"],
                    )
    if paused:
        notify(
            store, now, event="schedule_paused", line_id=line_id, task_id=task_id,
            report_id=row["report_id"], title=paused["title"], summary=paused["summary"],
            recommended_action="Answer the open decisions, then continue the schedule.",
            reply_args=["checkin", "approve", paused["checkin_id"], "--action", "continue"],
        )
    return {
        "review_id": review_id,
        "report_id": row["report_id"],
        "report_status": status,
        "needs_escalation": needs_escalation,
        "single_source_warnings": warnings,
        "checkin_id": checkin_id,
    }
