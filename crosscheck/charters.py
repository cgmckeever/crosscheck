"""Operator-approved charters. Loosening one always needs a fresh approval."""

import json

from . import validate as v
from .validate import Refusal

ACTIONS = ("follow_up", "fork_line", "synthesize", "emit_report", "escalate", "stop")
CAPS = ("max_rounds", "max_open_questions", "max_output_tokens")


def validate_charter(raw):
    raw = v.as_object(raw, "charter")
    rules = []
    for i, rule in enumerate(v.items(raw.get("follow_up_rules"), "follow_up_rules", True)):
        rule = v.as_object(rule, f"follow_up_rules[{i}]")
        rules.append({
            "id": v.text(rule.get("id"), f"follow_up_rules[{i}].id"),
            "when": v.text(rule.get("when"), f"follow_up_rules[{i}].when"),
            "action": v.choice(rule.get("action"), ACTIONS, f"follow_up_rules[{i}].action"),
        })
    v.unique([r["id"] for r in rules], "follow_up_rules id")
    return {
        "goal": v.text(raw.get("goal"), "goal"),
        "in_scope": v.text_list(raw.get("in_scope"), "in_scope"),
        "out_of_scope": v.text_list(raw.get("out_of_scope"), "out_of_scope"),
        "follow_up_rules": rules,
        "finished_when": v.text(raw.get("finished_when"), "finished_when"),
        "must_escalate": v.text_list(raw.get("must_escalate"), "must_escalate"),
        "max_rounds": v.integer(raw.get("max_rounds", 5), "max_rounds", 1),
        "max_open_questions": v.integer(raw.get("max_open_questions", 3), "max_open_questions", 1),
        "max_output_tokens": v.integer(raw.get("max_output_tokens"), "max_output_tokens", 1),
    }


def _only_tightens(old, new):
    """True if new equals old except for caps that are the same or lower."""
    return (all(old[k] == new[k] for k in old if k not in CAPS)
            and all(new[k] <= old[k] for k in CAPS))


def charter_row(store, line_id):
    store.line(line_id)
    row = store.one("SELECT * FROM charters WHERE line_id = ?", line_id)
    if row is None:
        raise Refusal(f"line {line_id} has no charter")
    return row


def set_charter(store, line_id, raw):
    new = validate_charter(raw)
    with store.tx() as db:
        store.line(line_id)
        row = store.one("SELECT * FROM charters WHERE line_id = ?", line_id)
        was_active = row is not None and row["status"] == "active"
        keep = was_active and _only_tightens(json.loads(row["body"]), new)
        status = "active" if keep else "pending_approval"
        db.execute(
            "INSERT INTO charters (line_id, status, body, updated_at) VALUES (?,?,?,?)"
            " ON CONFLICT (line_id) DO UPDATE SET status = excluded.status,"
            " body = excluded.body, updated_at = excluded.updated_at",
            (line_id, status, json.dumps(new), store.stamp()))
    return {"line_id": line_id, "status": status, "approval_reset": was_active and not keep}


def _change_status(store, line_id, allowed, status):
    with store.tx() as db:
        current = charter_row(store, line_id)["status"]
        if current not in allowed:
            raise Refusal(f"charter is {current}, not {' or '.join(allowed)}")
        db.execute("UPDATE charters SET status = ?, updated_at = ? WHERE line_id = ?",
                   (status, store.stamp(), line_id))
    return {"line_id": line_id, "status": status}


def show(store, line_id):
    row, line = charter_row(store, line_id), store.line(line_id)
    return {"line_id": line_id, "status": row["status"], "charter": json.loads(row["body"]),
            **{k: line[k] for k in ("rounds_since_checkin", "output_tokens_since_checkin",
                                    "empty_rounds_streak")}}


def register(cli):
    p = cli.command("charter set",
                    lambda s, a: set_charter(s, a.line_id, v.load_json_file(a.file)),
                    "propose or tighten a line's charter")
    p.add_argument("line_id")
    p.add_argument("file", metavar="charter.json")
    p = cli.command(
        "charter approve",
        lambda s, a: _change_status(s, a.line_id, ("pending_approval", "paused"), "active"),
        "approve a pending or paused charter")
    p.add_argument("line_id")
    p = cli.command("charter show", lambda s, a: show(s, a.line_id),
                    "show a charter and its counters")
    p.add_argument("line_id")
    p = cli.command("charter pause",
                    lambda s, a: _change_status(s, a.line_id, ("active",), "paused"),
                    "pause an active charter")
    p.add_argument("line_id")
