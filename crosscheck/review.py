"""Source-Checker review, check-ins and epistemic synthesis (E2, plus the E3.3 auto-pause)."""

import json

from . import notify, schedules
from .research import MARKS, findings_by_id, leaves, set_line_status
from .util import (
    Refusal,
    check_object,
    need_choice,
    need_list,
    need_str,
    new_id,
    nonblank,
    norm_name,
    squash,
    wants_nothing_next,
)

VERDICTS = ("holds", "overstated", "not_supported", "could_not_check")
RESUMABLE = ("limit_rounds", "limit_tokens", "empty_rounds", "escalation", "worker_failed")
STRENGTH = {"guess": 0, "derived": 1, "sourced": 2}


# -- source origins ----------------------------------------------------------------
def origin_groups(app, line_id):
    """Map source_id to an origin label. Sharing a final_url or a sha256 joins two sources."""
    parent = {}

    def find(node):
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    rows = app.all(
        "SELECT s.* FROM sources s JOIN tasks t ON t.task_id = s.task_id WHERE t.line_id = ? ORDER BY s.seq", line_id
    )
    for row in rows:
        parent[find(("url", row["final_url"]))] = find(("sha", row["sha256"]))
    return {row["source_id"]: find(("sha", row["sha256"])) for row in rows}


# -- check-ins ---------------------------------------------------------------------
def open_checkin(app, line_id, kind, title, summary, task_id=None, report_id=None, schedule_id=None):
    checkin_id = new_id("chk")
    app.insert(
        "checkins",
        checkin_id=checkin_id,
        line_id=line_id,
        task_id=task_id,
        report_id=report_id,
        schedule_id=schedule_id,
        kind=kind,
        status="open",
        title=title,
        summary=summary,
        created_at=app.stamp(),
    )
    return checkin_id


def halt_line(app, line_id, status, kind, title, summary, event="checkin_needed", task_id=None, report_id=None):
    """Pause or stop a line: its schedules pause, a check-in opens and a human is notified."""
    set_line_status(app, line_id, status)
    schedules.pause_line(app, line_id)
    checkin_id = open_checkin(app, line_id, kind, title, summary, task_id, report_id)
    advice = "Review the stop reason" if kind == "info" else "Review, then continue the line or leave it halted"
    reply = (checkin_id, "approve" if kind == "info" else "continue")
    parent = app.line(line_id)["parent_line_id"]
    notify.queue(app, event, line_id, title, summary, advice, task_id, report_id, parent, reply)
    return checkin_id


def checkin_list(app, line_id=None, status=None):
    keys = (
        "checkin_id",
        "line_id",
        "task_id",
        "report_id",
        "schedule_id",
        "kind",
        "status",
        "title",
        "summary",
        "action",
        "note",
    )
    if line_id is not None:
        app.line(line_id)
    rows = app.all(
        "SELECT * FROM checkins WHERE (?1 IS NULL OR line_id = ?1) AND (?2 IS NULL OR status = ?2) ORDER BY seq",
        line_id,
        status,
    )
    return {"checkins": [{key: row[key] for key in keys} for row in rows]}


def checkin_approve(app, checkin_id, action, note=None):
    with app.tx():
        checkin = app.one("SELECT * FROM checkins WHERE checkin_id = ?", checkin_id)
        if checkin is None:
            raise Refusal(f"unknown check-in {checkin_id!r}")
        if checkin["status"] != "open":
            raise Refusal(f"check-in {checkin_id} is already resolved")
        app.conn.execute(
            "UPDATE checkins SET status = 'resolved', action = ?, note = ?, resolved_at = ? WHERE checkin_id = ?",
            (action, note, app.stamp(), checkin_id),
        )
        kind, line_id = checkin["kind"], checkin["line_id"]
        status = app.line(line_id)["status"]
        # A line somebody closed in the meantime stays closed.
        if kind in RESUMABLE and action == "continue" and status != "closed":
            app.conn.execute(
                "UPDATE lines SET status = 'open', rounds_since_checkin = 0, output_tokens_since_checkin = 0,"
                " empty_rounds_streak = 0, token_limit_tripped = 0 WHERE line_id = ?",
                (line_id,),
            )
            app.conn.execute("UPDATE tasks SET returns_since_checkin = 0 WHERE line_id = ?", (line_id,))
            schedules.resume_line(app, line_id)
        elif kind == "unanswered_decisions" and action == "continue":
            schedule = app.schedule(checkin["schedule_id"])
            if schedule["status"] == "paused" and schedule["pause_reason"] == "unanswered_decisions":
                schedules.activate(app, schedule)
        elif kind == "fork_approval" and action in ("approve", "drop") and status == "pending_approval":
            set_line_status(app, line_id, "open" if action == "approve" else "stopped")
        status = app.line(line_id)["status"]
    return {
        "checkin_id": checkin_id,
        "line_id": line_id,
        "status": "resolved",
        "action": action,
        "line_status": status,
    }


# -- review ------------------------------------------------------------------------
def _validate_review(app, line_id, findings, review):
    check_object(review, "review")
    verdicts = {}
    for check in need_list(review, "checks", "review", dict):
        finding_id = need_str(check, "finding_id", "check")
        if finding_id not in findings:
            raise Refusal(f"review: unknown finding {finding_id!r}")
        if finding_id in verdicts:
            raise Refusal(f"review: finding {finding_id!r} is checked twice")
        verdicts[finding_id] = need_choice(check, "verdict", f"check {finding_id!r}", VERDICTS)
        need_str(check, "note", f"check {finding_id!r}", empty_ok=True)
    missing = [fid for fid, finding in findings.items() if finding["load_bearing"] and fid not in verdicts]
    if missing:
        raise Refusal(f"review: load-bearing findings not checked: {', '.join(missing)}")
    need_str(review, "counter_search_note", "review")
    need_str(review, "overall_note", "review", empty_ok=True)
    contradicts = []
    if review.get("contradicts_reports") is not None:
        contradicts = list(dict.fromkeys(need_list(review, "contradicts_reports", "review", str)))
    for report_id in contradicts:
        approved_report(app, line_id, report_id, "review: contradicts_reports")
    return verdicts, contradicts


def approved_report(app, line_id, report_id, what):
    row = app.one(
        "SELECT * FROM reports WHERE report_id = ? AND line_id = ? AND status = 'approved'", report_id, line_id
    )
    if row is None:
        raise Refusal(f"{what}: {report_id!r} is not an approved report in line {line_id}")
    return row


def _single_source_warnings(app, line_id, findings):
    cited = {fid: f["source_id"] for fid, f in findings.items() if f["load_bearing"] and f["mark"] == "sourced"}
    groups = origin_groups(app, line_id)
    return list(cited) if len({groups[source_id] for source_id in cited.values()}) < 2 else []


def _pause_if_unanswered(app, task, report_id):
    """E3.3: too many consecutive scheduled reports are still waiting for a human decision."""
    schedule = app.schedule(task["schedule_id"])
    if schedule["status"] != "active":
        return
    streak = 0
    for row in app.all(
        "SELECT EXISTS (SELECT 1 FROM checkins c WHERE c.report_id = r.report_id AND c.kind = 'decision'"
        " AND c.status = 'open') AS waiting FROM reports r JOIN tasks t ON t.task_id = r.task_id"
        " WHERE t.schedule_id = ? AND r.status = 'approved' ORDER BY r.seq DESC LIMIT ?",
        schedule["schedule_id"],
        schedule["pause_after"],
    ):
        if not row["waiting"]:
            break
        streak += 1
    if streak < schedule["pause_after"]:
        return
    schedules.set_paused(app, schedule["schedule_id"], "unanswered_decisions")
    title = f"Schedule paused: {squash(schedule['question'])}"
    summary = f"{streak} scheduled reports in a row are waiting for your decision."
    checkin_id = open_checkin(
        app,
        task["line_id"],
        "unanswered_decisions",
        title,
        summary,
        task["task_id"],
        report_id,
        schedule["schedule_id"],
    )
    notify.queue(
        app,
        "schedule_paused",
        task["line_id"],
        title,
        summary,
        "Answer the open decisions, then continue the schedule",
        task["task_id"],
        report_id,
        app.line(task["line_id"])["parent_line_id"],
        (checkin_id, "continue"),
    )


def review_submit(app, task_id, reviewer, review):
    reviewer = nonblank(reviewer, "--reviewer")
    with app.tx():
        task = app.task(task_id)
        line_id = task["line_id"]
        report = app.one(
            "SELECT * FROM reports WHERE task_id = ? AND status = 'submitted' ORDER BY seq DESC LIMIT 1", task_id
        )
        if report is None:
            raise Refusal(f"task {task_id} has no submitted report to review")
        if norm_name(reviewer) == norm_name(report["author"]):
            raise Refusal(f"{reviewer!r} wrote this report and cannot review it")
        report_id = report["report_id"]
        findings = findings_by_id(report)
        verdicts, contradicts = _validate_review(app, line_id, findings, review)
        bad = any(
            verdict == "not_supported" or (verdict == "overstated" and findings[fid]["load_bearing"])
            for fid, verdict in verdicts.items()
        )
        needs_escalation = any(
            verdict == "could_not_check" and findings[fid]["load_bearing"] for fid, verdict in verdicts.items()
        )
        warnings = _single_source_warnings(app, line_id, findings)
        report_status = "returned" if bad else "approved"
        review_id = new_id("rev")
        review_seq = app.insert(
            "reviews",
            review_id=review_id,
            report_id=report_id,
            line_id=line_id,
            reviewer=reviewer,
            report_status=report_status,
            needs_escalation=needs_escalation,
            single_source_warnings=json.dumps(warnings),
            content=json.dumps(review),
            created_at=app.stamp(),
        )
        app.conn.execute("UPDATE reports SET status = ? WHERE report_id = ?", (report_status, report_id))
        checkin_id = None
        if bad:
            app.conn.execute(
                "UPDATE tasks SET returns_since_checkin = returns_since_checkin + 1 WHERE task_id = ?", (task_id,)
            )
        else:
            app.conn.execute("UPDATE tasks SET status = 'closed' WHERE task_id = ?", (task_id,))
            for other in contradicts:
                app.insert(
                    "contradictions",
                    review_seq=review_seq,
                    line_id=line_id,
                    report_id=report_id,
                    contradicted_report_id=other,
                )
            if app.active_charter(line_id) is None:
                content = json.loads(report["content"])
                asks = not wants_nothing_next(content["next_task"])
                checkin_id = open_checkin(
                    app,
                    line_id,
                    "decision" if asks else "info",
                    f"{'Decide next step' if asks else 'Report approved'}: {squash(task['question'])}",
                    f"{squash(content['answer'])} Proposed next: {squash(content['next_task'])}",
                    task_id,
                    report_id,
                    task["schedule_id"],
                )
                if asks and task["schedule_id"]:
                    _pause_if_unanswered(app, task, report_id)
    return {
        "review_id": review_id,
        "report_id": report_id,
        "report_status": report_status,
        "needs_escalation": needs_escalation,
        "single_source_warnings": warnings,
        "checkin_id": checkin_id,
    }


def latest_review(app, report_id):
    return app.one("SELECT * FROM reviews WHERE report_id = ? ORDER BY seq DESC LIMIT 1", report_id)


# -- synthesis ---------------------------------------------------------------------
def effective_strength(findings, finding_id):
    """A derived finding is worth 'derived' at most, and only 'guess' if any leaf is a guess."""
    if any(findings[leaf]["mark"] == "guess" for leaf in leaves(findings, finding_id)):
        return 0
    return STRENGTH[findings[finding_id]["mark"]]


def verdicts_for(app, report_id):
    review = latest_review(app, report_id)
    return {check["finding_id"]: check["verdict"] for check in json.loads(review["content"])["checks"]}


def synth_due(app, line_id, threshold=3):
    app.line(line_id)
    # Reports count from the moment they are approved, i.e. by their approving review's row.
    since = app.value("SELECT after_review_seq FROM syntheses WHERE line_id = ? ORDER BY seq DESC LIMIT 1", line_id)
    since = since or 0
    approved = app.value(
        "SELECT COUNT(DISTINCT report_id) FROM reviews WHERE line_id = ? AND report_status = 'approved' AND seq > ?",
        line_id,
        since,
    )
    contradictions = app.value(
        "SELECT COUNT(*) FROM contradictions WHERE line_id = ? AND review_seq > ?", line_id, since
    )
    reasons = []
    if approved >= threshold:
        reasons.append("threshold_reached")
    if contradictions:
        reasons.append("contradiction_flagged")
    return {
        "line_id": line_id,
        "due": bool(reasons),
        "reasons": reasons,
        "approved_since_last": approved,
        "contradictions_since_last": contradictions,
    }


def synth_submit(app, line_id, author, synth):
    author = nonblank(author, "--author")
    check_object(synth, "synthesis")
    with app.tx():
        app.line(line_id)
        reports = {}

        def check_refs(item, what, empty_ok):
            refs = []
            for ref in need_list(item, "refs", what, dict, empty_ok=empty_ok):
                report_id, finding_id = need_str(ref, "report_id", what), need_str(ref, "finding_id", what)
                if report_id not in reports:
                    row = approved_report(app, line_id, report_id, what)
                    reports[report_id] = (row["author"], findings_by_id(row), verdicts_for(app, report_id))
                _, findings, verdicts = reports[report_id]
                if finding_id not in findings:
                    raise Refusal(f"{what}: report {report_id} has no finding {finding_id!r}")
                if verdicts.get(finding_id) != "holds":
                    raise Refusal(
                        f"{what}: finding {finding_id!r} in {report_id} was "
                        f"{verdicts.get(finding_id, 'never checked')}, only 'holds' can be cited"
                    )
                refs.append((findings, finding_id))
            return refs

        groups = origin_groups(app, line_id)
        independent = {}
        for item in need_list(synth, "agreements", "synthesis", dict):
            item_id = need_str(item, "id", "agreement")
            what = f"agreement {item_id!r}"
            if item_id in independent:
                raise Refusal(f"synthesis: duplicate agreement id {item_id!r}")
            need_str(item, "claim", what)
            mark = need_choice(item, "mark", what, MARKS)
            refs = check_refs(item, what, empty_ok=False)
            ceiling = min(effective_strength(findings, finding_id) for findings, finding_id in refs)
            if STRENGTH[mark] > ceiling:
                allowed = next(name for name, strength in STRENGTH.items() if strength == ceiling)
                raise Refusal(f"{what}: marked {mark!r} but its weakest reference only supports {allowed!r}")
            independent[item_id] = len(
                {
                    groups[findings[leaf]["source_id"]]
                    for findings, finding_id in refs
                    for leaf in leaves(findings, finding_id)
                    if findings[leaf]["mark"] == "sourced"
                }
            )
        for item in need_list(synth, "contradictions", "synthesis", dict):
            need_str(item, "claim", "contradiction")
            check_refs(item, "contradiction", empty_ok=True)
        need_list(synth, "unknowns", "synthesis", str)
        need_str(synth, "next_task", "synthesis")
        overlapping = sorted({norm_name(name) for name, _, _ in reports.values()} & {norm_name(author)})
        result = {
            "synth_id": new_id("syn"),
            "line_id": line_id,
            "independent_sources": independent,
            "independent_author": not overlapping,
            "overlapping_authors": overlapping,
        }
        app.insert(
            "syntheses",
            synth_id=result["synth_id"],
            line_id=line_id,
            author=author,
            content=json.dumps(synth),
            result=json.dumps(result),
            after_review_seq=app.value("SELECT COALESCE(MAX(seq), 0) FROM reviews"),
            created_at=app.stamp(),
        )
    return result
