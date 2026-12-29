"""Report schema, mechanical quote verification and Markdown rendering."""

import json
import re

from . import validate as v
from .fetcher import REDACTED, TRUNCATED, read_saved_copy
from .findings import derivation_order
from .store import new_id
from .validate import Refusal

MIN_QUOTE = 12


def normalize(text):
    return re.sub(r"\s+", " ", text).strip()


def quote_in(quote, text):
    """True if the normalized quote occurs verbatim without cutting a number short.

    "8 percent" is a substring of "18 percent" but not the same number, so a
    match that starts or ends in the middle of a number does not count.
    """
    start = text.find(quote)
    while start != -1:
        end = start + len(quote)
        cut_left = quote[0].isdigit() and re.search(r"\d[.,]?\Z", text[max(0, start - 2):start])
        cut_right = quote[-1].isdigit() and re.match(r"[.,]?\d", text[end:end + 2])
        if not cut_left and not cut_right:
            return True
        start = text.find(quote, start + 1)
    return False


def _check_quote(store, task_id, finding, where):
    source_id = v.text(finding.get("source_id"), f"{where}.source_id")
    source = store.one(
        "SELECT * FROM sources WHERE source_id = ? AND task_id = ?", source_id, task_id
    )
    if source is None:
        raise Refusal(f"{where}: source {source_id} does not belong to task {task_id}")
    quote = normalize(v.text(finding.get("quote"), f"{where}.quote"))
    if len(quote) < MIN_QUOTE:
        raise Refusal(f"{where}: quote must be at least {MIN_QUOTE} characters")
    if REDACTED in quote or TRUNCATED in quote:
        raise Refusal(f"{where}: quote must not contain {REDACTED} or {TRUNCATED}")
    if not quote_in(quote, normalize(read_saved_copy(store, source))):
        raise Refusal(f"{where}: quote does not appear verbatim in saved copy {source_id}")


def _finding(store, task_id, raw, index):
    where = f"findings[{index}]"
    raw = v.as_object(raw, where)
    finding = {
        "id": v.text(raw.get("id"), f"{where}.id"),
        "claim": v.text(raw.get("claim"), f"{where}.claim"),
        "mark": v.choice(raw.get("mark"), ("sourced", "derived", "guess"), f"{where}.mark"),
        "load_bearing": v.boolean(raw.get("load_bearing"), f"{where}.load_bearing"),
    }
    if finding["mark"] == "sourced":
        v.calendar_date(raw.get("read_date"), f"{where}.read_date")
        _check_quote(store, task_id, raw, where)
        finding.update({k: raw[k] for k in ("source_id", "read_date", "quote")})
    elif finding["mark"] == "derived":
        inputs = v.items(raw.get("derived_from"), f"{where}.derived_from", non_empty=True)
        finding["derived_from"] = [v.text(i, f"{where}.derived_from") for i in inputs]
        finding["derivation"] = v.text(raw.get("derivation"), f"{where}.derivation")
    return finding


def validate_report(store, task_id, raw):
    """Return the report reduced to its known fields, or refuse."""
    raw = v.as_object(raw, "report")
    body = {
        "question": v.text(raw.get("question"), "question"),
        "answer": v.text(raw.get("answer"), "answer"),
        "findings": [
            _finding(store, task_id, f, i)
            for i, f in enumerate(v.items(raw.get("findings"), "findings", non_empty=True))
        ],
        "confidence": v.choice(raw.get("confidence"), ("low", "medium", "high"), "confidence"),
        "confidence_why": v.text(raw.get("confidence_why"), "confidence_why"),
        "not_found": v.text_list(raw.get("not_found"), "not_found"),
        "next_task": v.text(raw.get("next_task"), "next_task"),
    }
    ids = [f["id"] for f in body["findings"]]
    v.unique(ids, "finding id")
    for f in body["findings"]:
        for ref in f.get("derived_from", ()):
            if ref not in ids:
                raise Refusal(f"finding {f['id']}: derived_from names unknown finding {ref}")
            if ref == f["id"]:
                raise Refusal(f"finding {f['id']}: derived_from refers to itself")
    derivation_order(body["findings"])  # refuses cycles
    return body


def finding_lines(f):
    """Markdown bullets for one finding. Text is flattened to a single line so a
    claim cannot forge extra headings or bullets."""
    bearing = ", load-bearing" if f["load_bearing"] else ""
    lines = [f"- **{normalize(f['id'])}** [{f['mark']}{bearing}] {normalize(f['claim'])}"]
    if f["mark"] == "sourced":
        lines.append(f"  - Source `{f['source_id']}`, read {f['read_date']}:"
                     f" \"{normalize(f['quote'])}\"")
    elif f["mark"] == "derived":
        inputs = ", ".join(normalize(i) for i in f["derived_from"])
        lines.append(f"  - From {inputs}: {normalize(f['derivation'])}")
    return lines


def render(report_id, task, author, changed, stamp, body):
    out = [
        f"# {normalize(body['question'])}", "",
        f"- Report: `{report_id}`", f"- Task: `{task['task_id']}`",
        f"- Decision it serves: {normalize(task['decision_for'])}",
        f"- Author: {normalize(author)}", f"- Submitted: {stamp}",
        f"- Changed since last time: {'yes' if changed else 'no'}", "",
        "## Answer", "", normalize(body["answer"]), "",
        f"Confidence: **{body['confidence']}**. {normalize(body['confidence_why'])}", "",
        "## Findings", "",
    ]
    for f in body["findings"]:
        out += finding_lines(f)
    out += ["", "## Not found", ""]
    out += [f"- {normalize(n)}" for n in body["not_found"]] or ["- Nothing listed."]
    out += ["", "## Next task", "", normalize(body["next_task"]), ""]
    return "\n".join(out)


def latest_report(store, task_id):
    return store.one("SELECT * FROM reports WHERE task_id = ? ORDER BY seq DESC LIMIT 1", task_id)


def submit_report(store, task_id, raw, author=None, changed=True):
    v.boolean(changed, "changed")
    with store.tx() as db:
        task = store.task(task_id)
        effective = (author or "").strip() or (task["author"] or "").strip()
        if not effective:
            raise Refusal("no author: pass --author or create the task with one")
        if task["status"] != "open":
            raise Refusal(f"task {task_id} is closed")
        store.open_line(task["line_id"])
        latest = latest_report(store, task_id)
        if latest is not None and latest["status"] != "returned":
            raise Refusal(f"task {task_id} already has a {latest['status']} report"
                          f" ({latest['report_id']})")
        body = validate_report(store, task_id, raw)
        report_id, stamp = new_id("rep"), store.stamp()
        path = store.report_path(report_id)
        db.execute(
            "INSERT INTO reports (report_id, task_id, line_id, author, status, changed, body,"
            " created_at) VALUES (?,?,?,?,'submitted',?,?,?)",
            (report_id, task_id, task["line_id"], effective, int(changed), json.dumps(body), stamp),
        )
        store.write_file(
            path, render(report_id, task, effective, changed, stamp, body).encode("utf-8"))
    return {"report_id": report_id, "task_id": task_id, "author": effective,
            "status": "submitted", "changed": changed, "report_path": str(path)}


def register(cli):
    p = cli.command(
        "report submit",
        lambda s, a: submit_report(s, a.task_id, v.load_json_file(a.file), a.author, a.changed),
        "submit a report; every quote is checked against its saved copy")
    p.add_argument("task_id")
    p.add_argument("file", metavar="report.json")
    p.add_argument("--author")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--changed", dest="changed", action="store_true", default=True)
    group.add_argument("--no-changed", dest="changed", action="store_false")
