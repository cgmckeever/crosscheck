"""Charters, the decision engine and the final brief (E4.1 to E4.3)."""

import json

from . import metrics, notify
from .research import add_line, add_task, check_open_questions, findings_by_id, set_line_status
from .review import approved_report, effective_strength, halt_line, open_checkin, origin_groups, verdicts_for
from .util import (
    Refusal,
    check_object,
    is_count,
    need_bool,
    need_choice,
    need_list,
    need_str,
    new_id,
    squash,
)

ACTIONS = ("follow_up", "fork_line", "synthesize", "emit_report", "escalate", "stop")
CAPS = ("max_rounds", "max_open_questions", "max_output_tokens")
CAP_DEFAULTS = {"max_rounds": 5, "max_open_questions": 3}


# -- charters ----------------------------------------------------------------------
def validate_charter(doc):
    check_object(doc, "charter")
    doc = {**CAP_DEFAULTS, **doc}
    need_str(doc, "goal", "charter")
    need_str(doc, "finished_when", "charter", empty_ok=True)
    for key in ("in_scope", "out_of_scope", "must_escalate"):
        need_list(doc, key, "charter", str)
    seen = set()
    for rule in need_list(doc, "follow_up_rules", "charter", dict, empty_ok=False):
        rule_id = need_str(rule, "id", "follow_up_rules")
        if rule_id in seen:
            raise Refusal(f"charter: duplicate rule id {rule_id!r}")
        seen.add(rule_id)
        need_str(rule, "when", f"rule {rule_id!r}")
        need_choice(rule, "action", f"rule {rule_id!r}", ACTIONS)
    for key in CAPS:
        if not is_count(doc.get(key), 1):
            raise Refusal(f"charter: {key!r} must be a whole number of at least 1")
    return doc


def _only_tightens(old, new):
    """True when nothing changed, or the only change is lower caps."""

    def terms(doc):
        return json.dumps({key: value for key, value in doc.items() if key not in CAPS}, sort_keys=True)

    return terms(old) == terms(new) and all(new[cap] <= old[cap] for cap in CAPS)


def _row(app, line_id):
    app.line(line_id)
    row = app.one("SELECT * FROM charters WHERE line_id = ?", line_id)
    if row is None:
        raise Refusal(f"line {line_id} has no charter")
    return row


def charter_set(app, line_id, doc):
    doc = validate_charter(doc)
    with app.tx():
        app.line(line_id)
        old = app.active_charter(line_id)
        status = "active" if old and _only_tightens(old, doc) else "pending_approval"
        app.conn.execute(
            "INSERT OR REPLACE INTO charters (line_id, status, content, updated_at) VALUES (?, ?, ?, ?)",
            (line_id, status, json.dumps(doc), app.stamp()),
        )
    return {"line_id": line_id, "status": status, "approval_reset": bool(old) and status != "active"}


def _move(app, line_id, allowed, status):
    with app.tx():
        current = _row(app, line_id)["status"]
        if current not in allowed:
            raise Refusal(f"charter for {line_id} is {current}, expected {' or '.join(allowed)}")
        app.conn.execute(
            "UPDATE charters SET status = ?, updated_at = ? WHERE line_id = ?", (status, app.stamp(), line_id)
        )
    return {"line_id": line_id, "status": status}


def charter_approve(app, line_id):
    return _move(app, line_id, ("pending_approval", "paused"), "active")


def charter_pause(app, line_id):
    return _move(app, line_id, ("active",), "paused")


def charter_show(app, line_id):
    row, line = _row(app, line_id), app.line(line_id)
    return {
        "line_id": line_id,
        "status": row["status"],
        "charter": json.loads(row["content"]),
        "rounds_since_checkin": line["rounds_since_checkin"],
        "output_tokens_since_checkin": line["output_tokens_since_checkin"],
        "empty_rounds_streak": line["empty_rounds_streak"],
    }


# -- decisions ---------------------------------------------------------------------
def _validate_decision(app, line_id, charter, decision):
    """Schema and provenance. Returns (action, source report row or None)."""
    check_object(decision, "decision")
    action = need_choice(decision, "action", "decision", ACTIONS)
    rule_id = need_str(decision, "rule_id", "decision", empty_ok=True)
    need_str(decision, "rationale", "decision")
    need_bool(decision, "found_new", "decision", default=True)
    required = {
        "follow_up": ("question", "decision_for"),
        "fork_line": ("fork_title", "fork_goal"),
        "escalate": ("reason",),
        "stop": ("reason",),
    }
    for key in required.get(action, ()):
        need_str(decision, key, f"{action} decision")
    optional = {"synthesize": "question", "emit_report": "title", "fork_line": "parent_finding_id"}.get(action)
    if optional and decision.get(optional) is not None:
        need_str(decision, optional, f"{action} decision")

    if "source_report_id" not in decision:
        raise Refusal("decision: 'source_report_id' is required (use null when there is none)")
    source_id = decision["source_report_id"]
    source = None
    if source_id is not None:
        need_str(decision, "source_report_id", "decision")
        source = approved_report(app, line_id, source_id, "decision: source_report_id")
    if action in ("escalate", "stop"):
        return action, source
    if source is None:
        approved = app.value("SELECT COUNT(*) FROM reports WHERE line_id = ? AND status = 'approved'", line_id)
        if action == "follow_up" and rule_id == "goal" and not approved:
            return action, None
        raise Refusal(f"decision: {action} must cite an approved report in source_report_id")
    if action in ("follow_up", "fork_line") and rule_id not in {rule["id"] for rule in charter["follow_up_rules"]}:
        raise Refusal(f"decision: rule_id {rule_id!r} is not in the active charter")
    if action == "fork_line":
        finding_id = decision.get("parent_finding_id")
        if finding_id is not None and finding_id not in findings_by_id(source):
            raise Refusal(f"decision: parent_finding_id {finding_id!r} is not in report {source_id}")
    return action, source


def _apply(app, line, charter, decision, action, source, result):
    """Steps 4 to 6 of E4.3, inside the caller's transaction."""
    line_id, title = line["line_id"], line["title"]
    report_id = source["report_id"] if source else None
    task_id = source["task_id"] if source else None
    ids = {"task_id": task_id, "report_id": report_id}

    if source and source["changed"] and not source["round_counted"]:
        app.conn.execute("UPDATE reports SET round_counted = 1 WHERE report_id = ?", (report_id,))
        streak = 0 if decision.get("found_new", True) else line["empty_rounds_streak"] + 1
        app.conn.execute("UPDATE lines SET empty_rounds_streak = ? WHERE line_id = ?", (streak, line_id))
        if streak >= 2:
            summary = f"{streak} rounds in a row found nothing new."
            result.update(action="stop", stop_reason="two_empty_rounds")
            result["checkin_id"] = halt_line(
                app, line_id, "stopped", "empty_rounds", f"Line stopped: {title}", summary, "line_stopped", **ids
            )
            return
        app.conn.execute(
            "UPDATE lines SET rounds_since_checkin = rounds_since_checkin + 1 WHERE line_id = ?", (line_id,)
        )
        line = app.line(line_id)

    if action in ("follow_up", "fork_line", "synthesize"):
        used, rounds = line["output_tokens_since_checkin"], line["rounds_since_checkin"]
        if line["token_limit_tripped"] or used >= charter["max_output_tokens"]:
            result.update(action="escalate", stop_reason="limit_tokens")
            result["checkin_id"] = metrics.trip_token_limit(
                app, line_id, f"{used} output tokens used of {charter['max_output_tokens']} allowed.", **ids
            )
            return
        if rounds >= charter["max_rounds"]:
            result.update(action="escalate", stop_reason="limit_rounds")
            summary = f"{rounds} rounds completed of {charter['max_rounds']} allowed. Blocked: {action}."
            result["checkin_id"] = halt_line(
                app, line_id, "paused", "limit_rounds", f"Round limit reached: {title}", summary, **ids
            )
            return
        if action != "fork_line":
            check_open_questions(app, line_id, charter)

    if action == "follow_up":
        result["created_task_id"] = add_task(
            app, line_id, decision["question"].strip(), decision["decision_for"].strip()
        )
    elif action == "synthesize":
        question = decision.get("question") or "Synthesize approved reports"
        result["created_task_id"] = add_task(app, line_id, question.strip(), line["goal"])
    elif action == "fork_line":
        fork_title, fork_goal = decision["fork_title"].strip(), decision["fork_goal"].strip()
        child = add_line(
            app,
            fork_title,
            fork_goal,
            "pending_approval",
            (line_id, report_id, decision.get("parent_finding_id")),
        )
        summary = f"Goal: {squash(fork_goal)} Why: {squash(decision['rationale'])}"
        checkin_id = open_checkin(app, child, "fork_approval", f"Approve new line: {squash(fork_title)}", summary, **ids)
        notify.queue(
            app,
            "line_forked",
            child,
            f"New line proposed: {squash(fork_title)}",
            summary,
            "Approve or drop the new line",
            parent=line_id,
            reply=(checkin_id, "approve"),
            **ids,
        )
        result.update(
            stop_reason="forked", forked_line_id=child, fork_status="pending_approval", checkin_id=checkin_id
        )
    elif action == "emit_report":
        set_line_status(app, line_id, "closed")
        brief_title = squash(decision.get("title") or title)
        path = write_brief(app, line_id, brief_title)
        result.update(stop_reason="finished", report_path=str(path))
        parent = line["parent_line_id"]
        notify.queue(app, "report_ready", line_id, brief_title, f"Brief: {path}", "Read the brief", parent=parent, **ids)
        notify.queue(
            app,
            "line_finished",
            line_id,
            f"Line finished: {title}",
            squash(decision["rationale"]),
            "No action needed",
            parent=parent,
            **ids,
        )
    elif action == "escalate":
        result["stop_reason"] = "escalated"
        result["checkin_id"] = halt_line(
            app, line_id, "paused", "escalation", f"Escalation: {title}", squash(decision["reason"]), **ids
        )
    elif action == "stop":
        result["stop_reason"] = "stopped"
        result["checkin_id"] = halt_line(
            app, line_id, "stopped", "info", f"Line stopped: {title}", squash(decision["reason"]), "line_stopped", **ids
        )


def decide(app, line_id, decision):
    with app.tx():
        line = app.open_line(line_id)
        charter = app.active_charter(line_id)
        if charter is None:
            raise Refusal(f"line {line_id} has no active charter")
        action, source = _validate_decision(app, line_id, charter, decision)
        result = {
            "decision_id": new_id("dec"),
            "action": action,
            "stop_reason": None,
            "created_task_id": None,
            "forked_line_id": None,
            "fork_status": None,
            "report_path": None,
            "checkin_id": None,
        }
        _apply(app, line, charter, decision, action, source, result)
        result["line_status"] = app.line(line_id)["status"]
        app.insert(
            "decisions",
            decision_id=result["decision_id"],
            line_id=line_id,
            source_report_id=decision["source_report_id"],
            requested=json.dumps(decision),
            result=json.dumps(result),
            created_at=app.stamp(),
        )
    return result


# -- final brief -------------------------------------------------------------------
def write_brief(app, line_id, title):
    groups = origin_groups(app, line_id)
    labels = {origin: f"O{number}" for number, origin in enumerate(dict.fromkeys(groups.values()), 1)}
    names = {strength: name for name, strength in {"guess": 0, "derived": 1, "sourced": 2}.items()}
    findings, unknowns, cited = [], [], set()
    for report in app.all("SELECT * FROM reports WHERE line_id = ? AND status = 'approved' ORDER BY seq", line_id):
        content, by_id, verdicts = json.loads(report["content"]), findings_by_id(report), verdicts_for(app, report["report_id"])
        for finding in content["findings"]:
            findings.append(
                {
                    "report_id": report["report_id"],
                    "finding_id": finding["id"],
                    "claim": finding["claim"],
                    "mark": finding["mark"],
                    "effective_mark": names[effective_strength(by_id, finding["id"])],
                    "load_bearing": finding["load_bearing"],
                    "verdict": verdicts.get(finding["id"], "not_checked"),
                    "source_id": finding["source_id"] if finding["mark"] == "sourced" else None,
                    "quote": finding["quote"] if finding["mark"] == "sourced" else None,
                    "derived_from": finding["derived_from"] if finding["mark"] == "derived" else [],
                }
            )
            cited.add(findings[-1]["source_id"])
        unknowns += content["not_found"]
    for row in app.all("SELECT content FROM syntheses WHERE line_id = ? ORDER BY seq", line_id):
        unknowns += json.loads(row["content"])["unknowns"]
    unknowns = list(dict.fromkeys(squash(item) for item in unknowns if item.strip()))
    sources = [
        {
            "source_id": row["source_id"],
            "url": row["url"],
            "final_url": row["final_url"],
            "sha256": row["sha256"],
            "file_path": str(app.source_path(row["source_id"])),
            "fetched_at": row["fetched_at"],
            "origin_group": labels[groups[row["source_id"]]],
        }
        for row in app.all(
            "SELECT s.* FROM sources s JOIN tasks t ON t.task_id = s.task_id WHERE t.line_id = ? ORDER BY s.seq", line_id
        )
        if row["source_id"] in cited
    ]
    forks = app.all("SELECT * FROM lines WHERE parent_line_id = ? ORDER BY seq", line_id)
    totals = metrics.summarize(app, line_id)["totals"]
    brief = {
        "line_id": line_id,
        "title": title,
        "findings": findings,
        "sources": sources,
        "unknowns": unknowns,
        "forked_lines": [fork["line_id"] for fork in forks],
        "metrics": totals,
    }

    out = [f"# {title}", "", f"Line `{line_id}`, finished {app.stamp()}.", "", f"Goal: {squash(app.line(line_id)['goal'])}"]
    out += ["", "## Findings", ""]
    for item in findings:
        weight = ", load-bearing" if item["load_bearing"] else ""
        out.append(
            f"- [{item['effective_mark']}{weight}] {squash(item['claim'])}"
            f" (`{item['report_id']}` {squash(item['finding_id'])}, review: {item['verdict']})"
        )
        if item["quote"]:
            out.append(f"  - \"{squash(item['quote'])}\" from `{item['source_id']}`")
    out += ["", "## Sources", "", "Sources with the same origin label count as one independent source.", ""]
    out += [
        f"- `{item['source_id']}` ({item['origin_group']}) {squash(item['final_url'])}, sha256 `{item['sha256']}`"
        for item in sources
    ] or ["- None"]
    out += ["", "## Unknowns", ""] + ([f"- {item}" for item in unknowns] or ["- None listed"])
    out += ["", "## Forked lines", ""]
    out += [f"- `{fork['line_id']}` ({fork['status']}) {squash(fork['title'])}" for fork in forks] or ["- None"]
    out += ["", "## Metrics", ""] + [f"- {key}: {value}" for key, value in totals.items()] + [""]

    path = app.report_path(f"{line_id}-brief")
    app.write_file(path, "\n".join(out).encode("utf-8"))
    data = json.dumps(brief, indent=2, ensure_ascii=False) + "\n"
    app.write_file(app.report_path(f"{line_id}-brief", ".json"), data.encode("utf-8"))
    return path
