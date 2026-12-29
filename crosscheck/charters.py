"""Epic 4.1: Charters and approval-reset gate."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import require_line
from crosscheck.errors import CrossCheckError

VALID_RULE_ACTIONS = frozenset(
    {"follow_up", "fork_line", "synthesize", "emit_report", "escalate", "stop"}
)
_CAP_FIELDS = ("max_rounds", "max_open_questions", "max_output_tokens")


def _require_pos_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise CrossCheckError(f"Charter '{name}' must be an integer >= 1.")
    return val


def validate_charter(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise CrossCheckError("Charter JSON must be an object.")

    goal = payload.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise CrossCheckError("Charter 'goal' must be a non-empty string.")

    in_scope = payload.get("in_scope")
    if not isinstance(in_scope, list) or not all(isinstance(x, str) for x in in_scope):
        raise CrossCheckError("Charter 'in_scope' must be a list of strings.")

    out_of_scope = payload.get("out_of_scope")
    if not isinstance(out_of_scope, list) or not all(isinstance(x, str) for x in out_of_scope):
        raise CrossCheckError("Charter 'out_of_scope' must be a list of strings.")

    rules_raw = payload.get("follow_up_rules")
    if not isinstance(rules_raw, list) or len(rules_raw) == 0:
        raise CrossCheckError("Charter 'follow_up_rules' must be a non-empty list.")

    seen_rule_ids: set[str] = set()
    normalized_rules: list[dict[str, str]] = []
    for idx, rule in enumerate(rules_raw):
        ctx = f"follow_up_rules[{idx}]"
        if not isinstance(rule, dict):
            raise CrossCheckError(f"Charter {ctx} must be an object.")
        rid = rule.get("id")
        if not isinstance(rid, str) or not rid.strip():
            raise CrossCheckError(f"Charter {ctx}: 'id' must be a non-empty string.")
        rid = rid.strip()
        if rid in seen_rule_ids:
            raise CrossCheckError(f"Charter duplicate rule id '{rid}'.")
        seen_rule_ids.add(rid)

        when = rule.get("when")
        if not isinstance(when, str) or not when.strip():
            raise CrossCheckError(f"Charter {ctx}: 'when' must be a non-empty string.")

        action = rule.get("action")
        if not isinstance(action, str) or action not in VALID_RULE_ACTIONS:
            raise CrossCheckError(
                f"Charter {ctx}: 'action' must be one of: {', '.join(sorted(VALID_RULE_ACTIONS))}."
            )
        normalized_rules.append({"id": rid, "when": when.strip(), "action": action})

    finished_when = payload.get("finished_when")
    if not isinstance(finished_when, str) or not finished_when.strip():
        raise CrossCheckError("Charter 'finished_when' must be a non-empty string.")

    must_escalate = payload.get("must_escalate")
    if not isinstance(must_escalate, list) or not all(isinstance(x, str) for x in must_escalate):
        raise CrossCheckError("Charter 'must_escalate' must be a list of strings.")

    max_rounds = _require_pos_int(payload.get("max_rounds", 5), "max_rounds")
    max_open_questions = _require_pos_int(payload.get("max_open_questions", 3), "max_open_questions")
    if "max_output_tokens" not in payload or payload["max_output_tokens"] is None:
        raise CrossCheckError("Charter 'max_output_tokens' is required and must be an integer >= 1.")
    max_output_tokens = _require_pos_int(payload["max_output_tokens"], "max_output_tokens")

    return {
        "goal": goal.strip(),
        "in_scope": list(in_scope),
        "out_of_scope": list(out_of_scope),
        "follow_up_rules": normalized_rules,
        "finished_when": finished_when.strip(),
        "must_escalate": list(must_escalate),
        "max_rounds": max_rounds,
        "max_open_questions": max_open_questions,
        "max_output_tokens": max_output_tokens,
    }


def _is_tightening_or_identical(old_cfg: dict[str, Any], new_cfg: dict[str, Any]) -> bool:
    """True iff all non-cap fields are identical and all numeric caps are <= prior values."""
    old_non_cap = {k: v for k, v in old_cfg.items() if k not in _CAP_FIELDS}
    new_non_cap = {k: v for k, v in new_cfg.items() if k not in _CAP_FIELDS}
    if old_non_cap != new_non_cap:
        return False
    return all(int(new_cfg[k]) <= int(old_cfg[k]) for k in _CAP_FIELDS)


def set_charter_data(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    payload: Any,
    now: datetime,
) -> dict[str, Any]:
    require_line(conn, line_id)
    new_cfg = validate_charter(payload)
    ts = format_timestamp(now)
    new_json = json.dumps(new_cfg, sort_keys=True)

    existing = conn.execute(
        "SELECT * FROM charters WHERE line_id = ?",
        (line_id,),
    ).fetchone()

    if existing is None:
        new_status = "pending_approval"
        approval_reset = False
        conn.execute(
            """
            INSERT INTO charters (
                line_id, status, charter_json,
                rounds_since_checkin, output_tokens_since_checkin,
                empty_rounds_streak, token_limit_tripped,
                created_at, updated_at
            ) VALUES (?, ?, ?, 0, 0, 0, 0, ?, ?)
            """,
            (line_id, new_status, new_json, ts, ts),
        )
    else:
        prior_status = existing["status"]
        if prior_status == "active":
            old_cfg = json.loads(existing["charter_json"])
            if _is_tightening_or_identical(old_cfg, new_cfg):
                new_status = "active"
                approval_reset = False
            else:
                new_status = "pending_approval"
                approval_reset = True
        else:
            new_status = "pending_approval"
            approval_reset = False

        conn.execute(
            """
            UPDATE charters
            SET status = ?, charter_json = ?, updated_at = ?
            WHERE line_id = ?
            """,
            (new_status, new_json, ts, line_id),
        )

    conn.commit()
    return {
        "line_id": line_id,
        "status": new_status,
        "approval_reset": approval_reset,
    }


def set_charter_file(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    charter_json_path: str,
    now: datetime,
) -> dict[str, Any]:
    path = Path(charter_json_path)
    if not path.is_file():
        raise CrossCheckError(f"Charter JSON file not found: '{charter_json_path}'.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CrossCheckError(f"Failed to parse charter JSON '{charter_json_path}': {exc}") from exc
    return set_charter_data(conn, line_id=line_id, payload=data, now=now)


def approve_charter(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    now: datetime,
) -> dict[str, Any]:
    require_line(conn, line_id)
    row = conn.execute("SELECT * FROM charters WHERE line_id = ?", (line_id,)).fetchone()
    if row is None:
        raise CrossCheckError(f"Line '{line_id}' has no charter to approve.")
    if row["status"] not in ("pending_approval", "paused"):
        raise CrossCheckError(
            f"Cannot approve charter for line '{line_id}': status is '{row['status']}' "
            "(must be 'pending_approval' or 'paused')."
        )
    ts = format_timestamp(now)
    conn.execute(
        "UPDATE charters SET status = 'active', updated_at = ? WHERE line_id = ?",
        (ts, line_id),
    )
    conn.commit()
    return {"line_id": line_id, "status": "active"}


def pause_charter(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    now: datetime,
) -> dict[str, Any]:
    require_line(conn, line_id)
    row = conn.execute("SELECT * FROM charters WHERE line_id = ?", (line_id,)).fetchone()
    if row is None:
        raise CrossCheckError(f"Line '{line_id}' has no charter to pause.")
    if row["status"] != "active":
        raise CrossCheckError(
            f"Cannot pause charter for line '{line_id}': status is '{row['status']}' (must be 'active')."
        )
    ts = format_timestamp(now)
    conn.execute(
        "UPDATE charters SET status = 'paused', updated_at = ? WHERE line_id = ?",
        (ts, line_id),
    )
    conn.commit()
    return {"line_id": line_id, "status": "paused"}


def show_charter(conn: sqlite3.Connection, *, line_id: str) -> dict[str, Any]:
    require_line(conn, line_id)
    row = conn.execute("SELECT * FROM charters WHERE line_id = ?", (line_id,)).fetchone()
    if row is None:
        raise CrossCheckError(f"Line '{line_id}' has no charter.")
    return {
        "line_id": line_id,
        "status": row["status"],
        "charter": json.loads(row["charter_json"]),
        "rounds_since_checkin": int(row["rounds_since_checkin"]),
        "output_tokens_since_checkin": int(row["output_tokens_since_checkin"]),
        "empty_rounds_streak": int(row["empty_rounds_streak"]),
    }
