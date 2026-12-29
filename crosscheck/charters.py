"""Charters: the operator-approved contract that lets a line run on its own."""

import json
import sqlite3

from .errors import CrossCheckError
from .schema import choice, integer, objects, strings, text
from .store import Store

ACTIONS = ("follow_up", "fork_line", "synthesize", "emit_report", "escalate", "stop")
CAPS = ("max_rounds", "max_open_questions", "max_output_tokens")
CAP_DEFAULTS = {"max_rounds": 5, "max_open_questions": 3}


def validate_charter(data: dict) -> dict:
    """Check a charter, fill in default caps and keep only recognized fields."""
    rules: dict[str, dict] = {}
    for position, raw in enumerate(objects(data, "follow_up_rules", "charter"), start=1):
        rule_id = text(raw, "id", f"rule #{position}")
        where = f"rule {rule_id}"
        if rule_id in rules:
            raise CrossCheckError(f"duplicate rule id: {rule_id}")
        rules[rule_id] = {"id": rule_id, "when": text(raw, "when", where),
                          "action": choice(raw, "action", ACTIONS, where)}
    if not rules:
        raise CrossCheckError("charter: `follow_up_rules` must not be empty")
    return {
        "goal": text(data, "goal", "charter"),
        "in_scope": strings(data, "in_scope", "charter"),
        "out_of_scope": strings(data, "out_of_scope", "charter"),
        "follow_up_rules": list(rules.values()),
        "finished_when": text(data, "finished_when", "charter"),
        "must_escalate": strings(data, "must_escalate", "charter"),
        **{cap: integer({**CAP_DEFAULTS, **data}, cap, "charter", minimum=1) for cap in CAPS},
    }


def get_charter(store: Store, line_id: str) -> sqlite3.Row | None:
    return store.conn.execute("SELECT * FROM charters WHERE line_id = ?", (line_id,)).fetchone()


def active_charter(store: Store, line_id: str) -> sqlite3.Row | None:
    charter = get_charter(store, line_id)
    return charter if charter and charter["status"] == "active" else None


def require_active_charter(store: Store, line_id: str) -> sqlite3.Row:
    charter = active_charter(store, line_id)
    if charter is None:
        raise CrossCheckError(f"line {line_id} has no active charter")
    return charter


def require_question_room(store: Store, line_id: str) -> None:
    """Refuse another task if an active charter's open-question cap is reached."""
    charter = active_charter(store, line_id)
    if charter is None:
        return
    cap = json.loads(charter["body_json"])["max_open_questions"]
    open_tasks = store.conn.execute(
        "SELECT count(*) FROM tasks WHERE line_id = ? AND status = 'open'", (line_id,)
    ).fetchone()[0]
    if open_tasks >= cap:
        raise CrossCheckError(
            f"limit_open_questions: line {line_id} has {open_tasks} open tasks (cap {cap})"
        )


def _only_tightens(old: dict, new: dict) -> bool:
    """True if nothing differs except caps that went down."""
    return all(new[key] <= old[key] if key in CAPS else new[key] == old[key] for key in new)


def charter_set(store: Store, line_id: str, data: dict) -> dict:
    charter = validate_charter(data)
    with store.transaction():
        store.get_line(line_id)
        current = get_charter(store, line_id)
        was_active = current is not None and current["status"] == "active"
        keeps = was_active and _only_tightens(json.loads(current["body_json"]), charter)
        status = "active" if keeps else "pending_approval"
        store.conn.execute(
            "INSERT INTO charters (line_id, status, body_json) VALUES (?, ?, ?)"
            " ON CONFLICT (line_id) DO UPDATE SET status = excluded.status,"
            " body_json = excluded.body_json",
            (line_id, status, json.dumps(charter)),
        )
    return {"line_id": line_id, "status": status, "approval_reset": was_active and not keeps}


def _transition(store: Store, line_id: str, allowed: tuple[str, ...], status: str) -> dict:
    with store.transaction():
        charter = _require_charter(store, line_id)
        if charter["status"] not in allowed:
            raise CrossCheckError(
                f"the charter of {line_id} is {charter['status']}, not {' or '.join(allowed)}"
            )
        store.conn.execute(
            "UPDATE charters SET status = ? WHERE line_id = ?", (status, line_id)
        )
    return {"line_id": line_id, "status": status}


def charter_approve(store: Store, line_id: str) -> dict:
    return _transition(store, line_id, ("pending_approval", "paused"), "active")


def charter_pause(store: Store, line_id: str) -> dict:
    return _transition(store, line_id, ("active",), "paused")


def _require_charter(store: Store, line_id: str) -> sqlite3.Row:
    store.get_line(line_id)
    charter = get_charter(store, line_id)
    if charter is None:
        raise CrossCheckError(f"line {line_id} has no charter")
    return charter


def charter_show(store: Store, line_id: str) -> dict:
    charter = _require_charter(store, line_id)
    return {
        "line_id": line_id,
        "status": charter["status"],
        "charter": json.loads(charter["body_json"]),
        "rounds_since_checkin": charter["rounds_since_checkin"],
        "output_tokens_since_checkin": charter["output_tokens_since_checkin"],
        "empty_rounds_streak": charter["empty_rounds_streak"],
    }
