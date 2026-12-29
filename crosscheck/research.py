"""Lines, report tasks and report submission with mechanical quote verification (E1)."""

import datetime as dt
import json
import re

from .fetcher import REDACTED, TRUNCATED, read_verified
from .util import (
    Refusal,
    check_object,
    need_bool,
    need_choice,
    need_list,
    need_str,
    new_id,
    nonblank,
    squash,
)

MARKS = ("sourced", "derived", "guess")
MIN_QUOTE = 12


# -- lines -----------------------------------------------------------------------
def add_line(app, title, goal, status="open", parent=(None, None, None)):
    line_id = new_id("line")
    app.insert(
        "lines",
        line_id=line_id,
        title=title,
        goal=goal,
        status=status,
        parent_line_id=parent[0],
        parent_report_id=parent[1],
        parent_finding_id=parent[2],
        created_at=app.stamp(),
    )
    return line_id


def line_create(app, title, goal):
    title, goal = nonblank(title, "--title"), nonblank(goal, "--goal")
    with app.tx():
        line_id = add_line(app, title, goal)
    return {"line_id": line_id, "title": title, "goal": goal, "status": "open"}


def line_list(app):
    keys = ("line_id", "title", "goal", "status", "parent_line_id", "parent_report_id", "parent_finding_id")
    return {"lines": [{key: row[key] for key in keys} for row in app.all("SELECT * FROM lines ORDER BY seq")]}


def set_line_status(app, line_id, status):
    app.conn.execute("UPDATE lines SET status = ? WHERE line_id = ?", (status, line_id))


def line_close(app, line_id):
    with app.tx():
        if app.line(line_id)["status"] == "closed":
            raise Refusal(f"line {line_id} is already closed")
        set_line_status(app, line_id, "closed")
    return {"line_id": line_id, "status": "closed"}


# -- tasks -----------------------------------------------------------------------
def add_task(app, line_id, question, decision_for, author=None, schedule_id=None, late=False):
    task_id = new_id("task")
    app.insert(
        "tasks",
        task_id=task_id,
        line_id=line_id,
        question=question,
        decision_for=decision_for,
        author=author,
        status="open",
        schedule_id=schedule_id,
        late=late,
        created_at=app.stamp(),
    )
    return task_id


def check_open_questions(app, line_id, charter):
    if charter and app.open_task_count(line_id) >= charter["max_open_questions"]:
        raise Refusal(f"limit_open_questions: line already has {charter['max_open_questions']} or more open tasks")


def task_create(app, line_id, question, decision_for, author=None):
    question, decision_for = nonblank(question, "--question"), nonblank(decision_for, "--decision-for")
    author = (author or "").strip() or None
    with app.tx():
        app.open_line(line_id)
        check_open_questions(app, line_id, app.active_charter(line_id))
        task_id = add_task(app, line_id, question, decision_for, author)
    return {
        "task_id": task_id,
        "line_id": line_id,
        "question": question,
        "decision_for": decision_for,
        "author": author,
        "status": "open",
    }


def _task_view(row):
    view = {key: row[key] for key in ("task_id", "line_id", "question", "decision_for", "author", "status")}
    view["scheduled"] = row["schedule_id"] is not None
    view["schedule_id"] = row["schedule_id"]
    view["late"] = bool(row["late"])
    return view


def task_list(app, line_id=None):
    if line_id is None:
        rows = app.all("SELECT * FROM tasks ORDER BY seq")
    else:
        app.line(line_id)
        rows = app.all("SELECT * FROM tasks WHERE line_id = ? ORDER BY seq", line_id)
    return {"tasks": [_task_view(row) for row in rows]}


def task_show(app, task_id):
    task = app.task(task_id)
    sources = [
        {
            "source_id": row["source_id"],
            "url": row["url"],
            "final_url": row["final_url"],
            "file_path": str(app.source_path(row["source_id"])),
            "sha256": row["sha256"],
            "truncated": bool(row["truncated"]),
            "redactions_count": row["redactions_count"],
            "fetched_at": row["fetched_at"],
        }
        for row in app.all("SELECT * FROM sources WHERE task_id = ? ORDER BY seq", task_id)
    ]
    reports = [
        {
            "report_id": row["report_id"],
            "author": row["author"],
            "status": row["status"],
            "changed": bool(row["changed"]),
            "report_path": str(app.report_path(row["report_id"])),
        }
        for row in app.all("SELECT * FROM reports WHERE task_id = ? ORDER BY seq", task_id)
    ]
    return {"task": _task_view(task), "sources": sources, "reports": reports}


# -- report validation -----------------------------------------------------------
def leaves(findings, finding_id):
    """IDs of the non-derived findings that finding_id ultimately rests on (itself if not derived)."""
    seen, stack, found = set(), [finding_id], set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        finding = findings[current]
        if finding["mark"] == "derived":
            stack.extend(finding["derived_from"])
        else:
            found.add(current)
    return found


def _check_acyclic(findings):
    """Kahn's algorithm: anything left over sits on or above a cycle."""
    waiting = {fid: set(f["derived_from"]) if f["mark"] == "derived" else set() for fid, f in findings.items()}
    dependents = {fid: [] for fid in findings}
    for fid, needs in waiting.items():
        for need in needs:
            dependents[need].append(fid)
    ready = [fid for fid, needs in waiting.items() if not needs]
    done = 0
    while ready:
        current = ready.pop()
        done += 1
        for fid in dependents[current]:
            waiting[fid].discard(current)
            if not waiting[fid]:
                ready.append(fid)
    if done != len(findings):
        raise Refusal("report: derived_from links form a cycle")


def _check_quote(app, task_id, finding, what, copies):
    source_id = need_str(finding, "source_id", what)
    read_date = need_str(finding, "read_date", what)
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", read_date):
            raise ValueError
        dt.date.fromisoformat(read_date)
    except ValueError:
        raise Refusal(f"{what}: 'read_date' must be a real date as YYYY-MM-DD")
    quote = squash(need_str(finding, "quote", what))
    if len(quote) < MIN_QUOTE:
        raise Refusal(f"{what}: quote must be at least {MIN_QUOTE} characters")
    if REDACTED in quote or TRUNCATED in quote:
        raise Refusal(f"{what}: quote must not contain {REDACTED} or {TRUNCATED}")
    if source_id not in copies:
        source = app.one("SELECT * FROM sources WHERE source_id = ? AND task_id = ?", source_id, task_id)
        if source is None:
            raise Refusal(f"{what}: source {source_id!r} does not belong to this task")
        copies[source_id] = squash(read_verified(app, source))
    if quote not in copies[source_id]:
        raise Refusal(f"{what}: quote is not verbatim in saved copy {source_id}")


def validate_report(app, task_id, report):
    check_object(report, "report")
    for key in ("question", "answer", "confidence_why", "next_task"):
        need_str(report, key, "report")
    need_choice(report, "confidence", "report", ("low", "medium", "high"))
    need_list(report, "not_found", "report", str)
    findings = {}
    for finding in need_list(report, "findings", "report", dict, empty_ok=False):
        finding_id = need_str(finding, "id", "finding")
        if finding_id in findings:
            raise Refusal(f"report: duplicate finding id {finding_id!r}")
        findings[finding_id] = finding
    copies = {}
    for finding_id, finding in findings.items():
        what = f"finding {finding_id!r}"
        need_str(finding, "claim", what)
        need_bool(finding, "load_bearing", what)
        mark = need_choice(finding, "mark", what, MARKS)
        if mark == "sourced":
            _check_quote(app, task_id, finding, what, copies)
        elif mark == "derived":
            need_str(finding, "derivation", what)
            for parent in need_list(finding, "derived_from", what, str, empty_ok=False):
                if parent == finding_id:
                    raise Refusal(f"{what}: cannot be derived from itself")
                if parent not in findings:
                    raise Refusal(f"{what}: derived_from names unknown finding {parent!r}")
    _check_acyclic(findings)


def render_report(report_id, task, author, changed, report, stamp):
    one = squash  # agent text stays on one line, so it cannot forge headings
    out = [
        f"# {one(report['question'])}",
        "",
        f"- Report: `{report_id}` (task `{task['task_id']}`, line `{task['line_id']}`)",
        f"- Author: {one(author)}",
        f"- Submitted: {stamp}",
        f"- Serves decision: {one(task['decision_for'])}",
        f"- Changed since last time: {'yes' if changed else 'no'}",
        "",
        "## Answer",
        "",
        one(report["answer"]),
        "",
        f"Confidence: **{report['confidence']}**. {one(report['confidence_why'])}",
        "",
        "## Findings",
        "",
    ]
    for finding in report["findings"]:
        weight = ", load-bearing" if finding["load_bearing"] else ""
        out.append(f"- **{one(finding['id'])}** [{finding['mark']}{weight}] {one(finding['claim'])}")
        if finding["mark"] == "sourced":
            out.append(f"  - Quote: \"{one(finding['quote'])}\"")
            out.append(f"  - Source: `{finding['source_id']}`, read {finding['read_date']}")
        elif finding["mark"] == "derived":
            out.append(f"  - From {', '.join(map(one, finding['derived_from']))}: {one(finding['derivation'])}")
    out += ["", "## Not found", ""]
    out += [f"- {one(item)}" for item in report["not_found"]] or ["- Nothing listed"]
    out += ["", "## Next task", "", one(report["next_task"]), ""]
    return "\n".join(out)


def report_submit(app, task_id, report, author=None, changed=True):
    with app.tx():
        task = app.task(task_id)
        author = (author or "").strip() or (task["author"] or "").strip()
        if not author:
            raise Refusal("report has no author: pass --author or set one on the task")
        if task["status"] != "open":
            raise Refusal(f"task {task_id} is closed")
        app.open_line(task["line_id"])
        latest = app.one("SELECT * FROM reports WHERE task_id = ? ORDER BY seq DESC LIMIT 1", task_id)
        if latest is not None and latest["status"] != "returned":
            raise Refusal(f"task {task_id} already has a {latest['status']} report")
        validate_report(app, task_id, report)
        report_id = new_id("rep")
        path = app.report_path(report_id)
        app.insert(
            "reports",
            report_id=report_id,
            task_id=task_id,
            line_id=task["line_id"],
            author=author,
            status="submitted",
            changed=changed,
            content=json.dumps(report),
            created_at=app.stamp(),
        )
        app.write_file(path, render_report(report_id, task, author, changed, report, app.stamp()).encode("utf-8"))
    return {
        "report_id": report_id,
        "task_id": task_id,
        "author": author,
        "status": "submitted",
        "changed": changed,
        "report_path": str(path),
    }


def findings_by_id(report_row):
    return {finding["id"]: finding for finding in json.loads(report_row["content"])["findings"]}
