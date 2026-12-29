"""Independent Source-Checker review."""

import json

from . import notify, schedules
from . import validate as v
from .checkins import open_checkin
from .findings import origin_groups
from .lines import active_charter
from .reports import latest_report
from .store import new_id
from .validate import Refusal

VERDICTS = ("holds", "overstated", "not_supported", "could_not_check")


def validate_review(store, report, raw):
    raw = v.as_object(raw, "review")
    findings = {f["id"]: f for f in json.loads(report["body"])["findings"]}
    checks = []
    for i, check in enumerate(v.items(raw.get("checks"), "checks")):
        check = v.as_object(check, f"checks[{i}]")
        checks.append({
            "finding_id": v.text(check.get("finding_id"), f"checks[{i}].finding_id"),
            "verdict": v.choice(check.get("verdict"), VERDICTS, f"checks[{i}].verdict"),
            "note": v.any_text(check.get("note"), f"checks[{i}].note"),
        })
    checked = [c["finding_id"] for c in checks]
    v.unique(checked, "finding_id in checks")
    for finding_id in checked:
        if finding_id not in findings:
            raise Refusal(f"checks names unknown finding {finding_id}")
    for f in findings.values():
        if f["load_bearing"] and f["id"] not in checked:
            raise Refusal(f"load-bearing finding {f['id']} was not checked")
    contradicts = v.text_list(raw.get("contradicts_reports", []), "contradicts_reports")
    for report_id in contradicts:
        if not store.one(
            "SELECT 1 FROM reports WHERE report_id = ? AND line_id = ? AND status = 'approved'",
            report_id, report["line_id"],
        ):
            raise Refusal(f"contradicts_reports: {report_id} is not an approved report in this line")
    return {"checks": checks,
            "counter_search_note": v.text(raw.get("counter_search_note"), "counter_search_note"),
            "overall_note": v.any_text(raw.get("overall_note"), "overall_note"),
            "contradicts_reports": list(dict.fromkeys(contradicts))}


def line_origins(store, line_id):
    return origin_groups(store.all("SELECT * FROM sources WHERE line_id = ?", line_id))


def _single_source_warnings(store, line_id, findings):
    bearing = [f for f in findings if f["load_bearing"] and f["mark"] == "sourced"]
    origins = line_origins(store, line_id)
    if len({origins[f["source_id"]] for f in bearing}) >= 2:
        return []
    return [f["id"] for f in bearing]


def _pause_if_unanswered(store, task, report):
    """Pause the schedule once its latest approved reports all await a decision."""
    sched = store.schedule(task["schedule_id"])
    if sched["status"] != "active":
        return
    streak = 0
    for row in store.all(
        "SELECT EXISTS (SELECT 1 FROM checkins c WHERE c.report_id = r.report_id"
        "   AND c.kind = 'decision' AND c.status = 'open') AS waiting"
        " FROM reports r JOIN tasks t USING (task_id)"
        " WHERE t.schedule_id = ? AND r.status = 'approved' ORDER BY r.seq DESC LIMIT ?",
        sched["schedule_id"], sched["pause_after"],
    ):
        if not row["waiting"]:
            break
        streak += 1
    if streak < sched["pause_after"]:
        return
    schedules.pause(store, sched["schedule_id"], schedules.UNANSWERED)
    title = f"Schedule paused: {sched['question']}"
    summary = f"{streak} scheduled reports in a row are waiting for a decision."
    checkin_id = open_checkin(store, task["line_id"], "unanswered_decisions", title, summary,
                              task_id=task["task_id"], report_id=report["report_id"],
                              schedule_id=sched["schedule_id"])
    notify.queue(store, "schedule_paused", task["line_id"], title, summary,
                 "Answer the open decisions, then continue the schedule.",
                 task_id=task["task_id"], report_id=report["report_id"],
                 reply=(checkin_id, "continue"))


def submit_review(store, task_id, reviewer, raw):
    v.text(reviewer, "--reviewer")
    with store.tx() as db:
        task = store.task(task_id)
        report = latest_report(store, task_id)
        if report is None or report["status"] != "submitted":
            raise Refusal(f"task {task_id} has no submitted report to review")
        if v.identity(reviewer) == v.identity(report["author"]):
            raise Refusal(f"{reviewer} wrote this report and cannot review it")
        review = validate_review(store, report, raw)

        report_id, line_id = report["report_id"], report["line_id"]
        body = json.loads(report["body"])
        bearing = {f["id"] for f in body["findings"] if f["load_bearing"]}
        verdicts = {c["finding_id"]: c["verdict"] for c in review["checks"]}
        returned = any(verdict == "not_supported" or (verdict == "overstated" and f in bearing)
                       for f, verdict in verdicts.items())
        status = "returned" if returned else "approved"
        escalate = any(verdicts[f] == "could_not_check" for f in bearing)
        warnings = _single_source_warnings(store, line_id, body["findings"])
        review_id = new_id("rev")
        db.execute(
            "INSERT INTO reviews (review_id, report_id, reviewer, report_status, needs_escalation,"
            " single_source_warnings, body, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (review_id, report_id, reviewer.strip(), status, int(escalate), json.dumps(warnings),
             json.dumps(review), store.stamp()))
        db.execute("UPDATE reports SET status = ? WHERE report_id = ?", (status, report_id))

        checkin_id = None
        if returned:
            db.execute("UPDATE tasks SET returns = returns + 1 WHERE task_id = ?", (task_id,))
        else:
            db.execute("UPDATE tasks SET status = 'closed' WHERE task_id = ?", (task_id,))
            db.executemany(
                "INSERT INTO contradictions (line_id, report_id, contradicted_report_id)"
                " VALUES (?,?,?)",
                [(line_id, report_id, other) for other in review["contradicts_reports"]])
            if active_charter(store, line_id) is None:
                done = v.none_needed(body["next_task"])
                checkin_id = open_checkin(
                    store, line_id, "info" if done else "decision",
                    f"Report approved: {body['question']}",
                    body["answer"] if done
                    else f"{body['answer']} Proposed next: {body['next_task']}",
                    task_id=task_id, report_id=report_id, schedule_id=task["schedule_id"])
                if task["schedule_id"] and not done:
                    _pause_if_unanswered(store, task, report)
    return {"review_id": review_id, "report_id": report_id, "report_status": status,
            "needs_escalation": escalate, "single_source_warnings": warnings,
            "checkin_id": checkin_id}


def latest_review(store, report_id):
    return store.one(
        "SELECT * FROM reviews WHERE report_id = ? ORDER BY seq DESC LIMIT 1", report_id)


def register(cli):
    def handler(store, args):
        notify.configure(store)
        return submit_review(store, args.task_id, args.reviewer, v.load_json_file(args.file))

    p = cli.command("review submit", handler,
                    "review the submitted report of a task (never your own)")
    p.add_argument("task_id")
    p.add_argument("file", metavar="review.json")
    p.add_argument("--reviewer", required=True)
