"""Lines of questions and report tasks."""

import json

from . import validate as v
from .store import new_id
from .validate import Refusal


def init(store, max_source_bytes):
    if max_source_bytes is not None:
        v.integer(max_source_bytes, "--max-source-bytes", 1)
    cap = store.init(max_source_bytes)
    return {"root": str(store.root), "db_path": str(store.db_path), "max_source_bytes": cap}


# -- lines ---------------------------------------------------------------
def insert_line(store, title, goal, status="open", parent=(None, None, None)):
    line_id = new_id("line")
    store.db.execute(
        "INSERT INTO lines (line_id, title, goal, status, parent_line_id, parent_report_id,"
        " parent_finding_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (line_id, title, goal, status, *parent, store.stamp()),
    )
    return line_id


def create_line(store, title, goal):
    v.text(title, "--title")
    v.text(goal, "--goal")
    with store.tx():
        line_id = insert_line(store, title, goal)
    return {"line_id": line_id, "title": title, "goal": goal, "status": "open"}


def list_lines(store):
    keys = ("line_id", "title", "goal", "status", "parent_line_id", "parent_report_id",
            "parent_finding_id")
    rows = store.all("SELECT * FROM lines ORDER BY seq")
    return {"lines": [{k: r[k] for k in keys} for r in rows]}


def close_line(store, line_id):
    with store.tx():
        if store.line(line_id)["status"] == "closed":
            raise Refusal(f"line {line_id} is already closed")
        store.set_line_status(line_id, "closed")
    return {"line_id": line_id, "status": "closed"}


# -- tasks ---------------------------------------------------------------
def active_charter(store, line_id):
    """The charter body if the line has an active charter, else None."""
    row = store.one(
        "SELECT body FROM charters WHERE line_id = ? AND status = 'active'", line_id
    )
    return json.loads(row["body"]) if row else None


def check_open_questions(store, line_id, charter):
    count = store.one(
        "SELECT COUNT(*) AS n FROM tasks WHERE line_id = ? AND status = 'open'", line_id
    )["n"]
    if charter is not None and count >= charter["max_open_questions"]:
        raise Refusal(
            f"limit_open_questions: line {line_id} already has {count} open tasks"
            f" (max {charter['max_open_questions']})"
        )


def insert_task(store, line_id, question, decision_for, author=None, schedule_id=None, late=False):
    task_id = new_id("task")
    store.db.execute(
        "INSERT INTO tasks (task_id, line_id, question, decision_for, author, schedule_id, late,"
        " created_at) VALUES (?,?,?,?,?,?,?,?)",
        (task_id, line_id, question, decision_for, author, schedule_id, int(late), store.stamp()),
    )
    return task_id


def create_task(store, line_id, question, decision_for, author):
    v.text(question, "--question")
    v.text(decision_for, "--decision-for")
    v.optional_text(author, "--author")
    with store.tx():
        store.open_line(line_id)
        check_open_questions(store, line_id, active_charter(store, line_id))
        task_id = insert_task(store, line_id, question, decision_for, author)
    return {"task_id": task_id, "line_id": line_id, "question": question,
            "decision_for": decision_for, "author": author, "status": "open"}


def task_view(row):
    view = {k: row[k] for k in ("task_id", "line_id", "question", "decision_for", "author",
                                "status", "schedule_id")}
    return {**view, "scheduled": row["schedule_id"] is not None, "late": bool(row["late"])}


def list_tasks(store, line_id):
    if line_id is not None:
        store.line(line_id)
    rows = store.all(
        "SELECT * FROM tasks WHERE ?1 IS NULL OR line_id = ?1 ORDER BY seq", line_id
    )
    return {"tasks": [task_view(r) for r in rows]}


def show_task(store, task_id):
    task = store.task(task_id)
    sources = [
        {**{k: r[k] for k in ("source_id", "url", "final_url", "sha256", "redactions_count",
                              "fetched_at")},
         "file_path": str(store.source_path(r["source_id"])), "truncated": bool(r["truncated"])}
        for r in store.all("SELECT * FROM sources WHERE task_id = ? ORDER BY seq", task_id)
    ]
    reports = [
        {"report_id": r["report_id"], "author": r["author"], "status": r["status"],
         "changed": bool(r["changed"]), "report_path": str(store.report_path(r["report_id"]))}
        for r in store.all("SELECT * FROM reports WHERE task_id = ? ORDER BY seq", task_id)
    ]
    return {"task": task_view(task), "sources": sources, "reports": reports}


def register(cli):
    p = cli.command("init", lambda s, a: init(s, a.max_source_bytes),
                    "create or re-open the data directory", needs_db=False)
    p.add_argument("--max-source-bytes", type=int, metavar="N")

    p = cli.command("line create", lambda s, a: create_line(s, a.title, a.goal),
                    "start a line of questions")
    p.add_argument("--title", required=True)
    p.add_argument("--goal", required=True)
    cli.command("line list", lambda s, a: list_lines(s), "list every line")
    p = cli.command("line close", lambda s, a: close_line(s, a.line_id), "close a line")
    p.add_argument("line_id")

    p = cli.command(
        "task create",
        lambda s, a: create_task(s, a.line, a.question, a.decision_for, a.author),
        "add a report task to an open line")
    p.add_argument("--line", required=True)
    p.add_argument("--question", required=True)
    p.add_argument("--decision-for", required=True)
    p.add_argument("--author")
    p = cli.command("task list", lambda s, a: list_tasks(s, a.line), "list tasks")
    p.add_argument("--line")
    p = cli.command("task show", lambda s, a: show_task(s, a.task_id),
                    "show one task with its sources and reports")
    p.add_argument("task_id")
