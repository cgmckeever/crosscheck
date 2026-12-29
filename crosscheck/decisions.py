"""The decision engine: provenance checks, rounds, brakes, then one action."""

import json

from . import brief, notify
from . import validate as v
from .brakes import halt, trip_tokens
from .charters import ACTIONS
from .checkins import open_checkin
from .lines import active_charter, check_open_questions, insert_line, insert_task
from .store import new_id
from .validate import Refusal


def validate_decision(store, line, charter, raw):
    """Return (decision, source report row or None), or refuse."""
    raw = v.as_object(raw, "decision")
    action = v.choice(raw.get("action"), ACTIONS, "action")
    source_id = v.optional_text(raw.get("source_report_id"), "source_report_id")
    d = {"action": action, "rule_id": v.any_text(raw.get("rule_id"), "rule_id"),
         "source_report_id": source_id, "rationale": v.text(raw.get("rationale"), "rationale"),
         "found_new": v.boolean(raw.get("found_new", True), "found_new")}
    if action == "follow_up":
        d["question"] = v.text(raw.get("question"), "question")
        d["decision_for"] = v.text(raw.get("decision_for"), "decision_for")
    elif action == "fork_line":
        d["fork_title"] = v.text(raw.get("fork_title"), "fork_title")
        d["fork_goal"] = v.text(raw.get("fork_goal"), "fork_goal")
        d["parent_finding_id"] = v.optional_text(raw.get("parent_finding_id"), "parent_finding_id")
    elif action == "synthesize":
        d["question"] = (v.optional_text(raw.get("question"), "question")
                         or "Synthesize approved reports")
        d["decision_for"] = (v.optional_text(raw.get("decision_for"), "decision_for")
                             or line["goal"])
    elif action == "emit_report":
        d["title"] = v.optional_text(raw.get("title"), "title") or line["title"]
    else:
        d["reason"] = v.text(raw.get("reason"), "reason")

    source = None
    if source_id is not None:
        source = store.one(
            "SELECT * FROM reports WHERE report_id = ? AND line_id = ? AND status = 'approved'",
            source_id, line["line_id"])
        if source is None:
            raise Refusal(f"source_report_id {source_id} is not an approved report in this line")
    elif action not in ("escalate", "stop"):
        first = action == "follow_up" and d["rule_id"] == "goal" and not store.one(
            "SELECT 1 FROM reports WHERE line_id = ? AND status = 'approved' LIMIT 1",
            line["line_id"])
        if not first:
            raise Refusal(f"{action} must cite an approved source_report_id (only the first"
                          " follow_up of a line may cite rule_id \"goal\" and null)")
    if action in ("follow_up", "fork_line") and source is not None:
        if d["rule_id"] not in {r["id"] for r in charter["follow_up_rules"]}:
            raise Refusal(f"rule_id {d['rule_id']!r} is not in the active charter")
    if d.get("parent_finding_id") is not None:
        known = {f["id"] for f in json.loads(source["body"])["findings"]}
        if d["parent_finding_id"] not in known:
            raise Refusal(f"parent_finding_id {d['parent_finding_id']} is not in {source_id}")
    return d, source


def _count_round(store, line, source, found_new):
    """Count the round this report completes. Returns the empty-round streak."""
    streak = 0 if found_new else line["empty_rounds_streak"] + 1
    store.db.execute("UPDATE reports SET round_counted = 1 WHERE report_id = ?",
                     (source["report_id"],))
    store.db.execute("UPDATE lines SET empty_rounds_streak = ? WHERE line_id = ?",
                     (streak, line["line_id"]))
    if streak < 2:
        store.db.execute(
            "UPDATE lines SET rounds_since_checkin = rounds_since_checkin + 1 WHERE line_id = ?",
            (line["line_id"],))
    return streak


def _tripped_brake(store, line_id, charter, refs):
    """Trip the token or round brake if due. Returns outcome fields or None."""
    line = store.line(line_id)
    used, cap = line["output_tokens_since_checkin"], charter["max_output_tokens"]
    if used >= cap or line["token_limit_tripped"]:
        return {"action": "escalate", "stop_reason": "limit_tokens",
                "checkin_id": trip_tokens(store, line, used, cap)}
    rounds = line["rounds_since_checkin"]
    if rounds >= charter["max_rounds"]:
        return {"action": "escalate", "stop_reason": "limit_rounds", "checkin_id": halt(
            store, line_id, "paused", "limit_rounds", f"Round limit reached: {line['title']}",
            f"{rounds} rounds completed since the last check-in (limit {charter['max_rounds']}).",
            **refs)}
    return None


def _apply(store, line, d, refs):
    """Carry out the requested action. Returns the outcome fields that differ."""
    line_id, action = line["line_id"], d["action"]
    if action in ("follow_up", "synthesize"):
        return {"created_task_id": insert_task(store, line_id, d["question"], d["decision_for"])}
    if action == "fork_line":
        child = insert_line(store, d["fork_title"], d["fork_goal"], "pending_approval",
                            (line_id, d["source_report_id"], d["parent_finding_id"]))
        title = f"Fork proposed: {d['fork_title']}"
        summary = f"{d['fork_goal']} Why: {d['rationale']}"
        checkin_id = open_checkin(store, child, "fork_approval", title, summary, **refs)
        notify.queue(store, "line_forked", child, title, summary,
                     "Approve or drop the new line.", reply=(checkin_id, "approve"), **refs)
        return {"stop_reason": "forked", "forked_line_id": child,
                "fork_status": "pending_approval", "checkin_id": checkin_id}
    if action == "emit_report":
        store.set_line_status(line_id, "closed")
        path = str(brief.write(store, line, d["title"]))
        notify.queue(store, "report_ready", line_id, d["title"], f"Brief written to {path}",
                     "Read the brief.", **refs)
        notify.queue(store, "line_finished", line_id, d["title"], d["rationale"],
                     "No action needed.", **refs)
        return {"stop_reason": "finished", "report_path": path}
    if action == "escalate":
        return {"stop_reason": "escalated", "checkin_id": halt(
            store, line_id, "paused", "escalation", f"Escalated: {line['title']}", d["reason"],
            **refs)}
    return {"stop_reason": "stopped", "checkin_id": halt(
        store, line_id, "stopped", "info", f"Stopped: {line['title']}", d["reason"],
        event="line_stopped", reply_action="approve", **refs)}


def decide(store, line_id, raw):
    """Apply one decision atomically. Returns (result, whether a round was counted)."""
    with store.tx() as db:
        line = store.open_line(line_id)
        charter = active_charter(store, line_id)
        if charter is None:
            raise Refusal(f"line {line_id} has no active charter")
        d, source = validate_decision(store, line, charter, raw)
        refs = {"report_id": source["report_id"], "task_id": source["task_id"]} if source else {}

        outcome = None
        new_round = source is not None and source["changed"] and not source["round_counted"]
        if new_round and _count_round(store, line, source, d["found_new"]) >= 2:
            outcome = {"action": "stop", "stop_reason": "two_empty_rounds", "checkin_id": halt(
                store, line_id, "stopped", "empty_rounds", f"Nothing new: {line['title']}",
                "Two rounds in a row found nothing new.", event="line_stopped", **refs)}
        elif d["action"] in ("follow_up", "fork_line", "synthesize"):
            outcome = _tripped_brake(store, line_id, charter, refs)
            if outcome is None and d["action"] != "fork_line":
                check_open_questions(store, line_id, charter)
        if outcome is None:
            outcome = _apply(store, line, d, refs)

        decision_id = new_id("dec")
        result = {"decision_id": decision_id, "action": d["action"], "stop_reason": None,
                  "created_task_id": None, "forked_line_id": None, "fork_status": None,
                  "report_path": None, "checkin_id": None, **outcome,
                  "line_status": store.line(line_id)["status"]}
        db.execute(
            "INSERT INTO decisions (decision_id, line_id, requested, outcome, created_at)"
            " VALUES (?,?,?,?,?)",
            (decision_id, line_id, json.dumps(d), json.dumps(result), store.stamp()))
    return result, bool(new_round)


def register(cli):
    def handler(store, a):
        notify.configure(store, a.notify_cmd, a.notify_timeout)
        return decide(store, a.line_id, v.load_json_file(a.file))[0]

    p = cli.command("decide", handler, "apply one planner decision under the active charter")
    p.add_argument("line_id")
    p.add_argument("file", metavar="decision.json")
    notify.add_arguments(p)
