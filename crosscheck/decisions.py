"""The decision engine: provenance, round counting, brakes and actions."""

import json
import sqlite3
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime

from .briefs import build_brief, render_brief
from .charters import (
    ACTIONS, active_charter, get_charter, require_active_charter, require_question_room,
)
from .checkins import halt_line, open_checkin
from .clock import format_utc
from .commands import insert_task
from .errors import CrossCheckError
from .metrics import over_token_limit, trip_token_limit
from .notify import Notifier, checkin_needed
from .schema import choice, string, text
from .store import Store, new_id, replaced_file

CREATING_ACTIONS = ("follow_up", "fork_line", "synthesize")
MAX_EMPTY_ROUNDS = 2


@dataclass
class Outcome:
    """What a decision did. `events` are sent once it is committed."""

    action: str
    stop_reason: str | None = None
    created_task_id: str | None = None
    forked_line_id: str | None = None
    report_path: str | None = None
    checkin_id: str | None = None
    events: list[dict] = field(default_factory=list)


def validate_decision(data: dict, line: sqlite3.Row) -> dict:
    action = choice(data, "action", ACTIONS, "decision")
    decision = {
        "action": action,
        "rule_id": string(data, "rule_id", "decision"),
        "rationale": text(data, "rationale", "decision"),
        "found_new": data.get("found_new", True),
    }
    if "source_report_id" not in data:
        raise CrossCheckError("decision: `source_report_id` is required (a report id or null)")
    decision["source_report_id"] = _optional(data, "source_report_id")
    if not isinstance(decision["found_new"], bool):
        raise CrossCheckError("decision: `found_new` must be true or false")

    if action == "follow_up":
        fields = {key: text(data, key, "decision") for key in ("question", "decision_for")}
    elif action == "fork_line":
        fields = {key: text(data, key, "decision") for key in ("fork_title", "fork_goal")}
        fields["parent_finding_id"] = _optional(data, "parent_finding_id")
    elif action == "synthesize":
        fields = {"question": _optional(data, "question", "Synthesize approved reports"),
                  "decision_for": _optional(data, "decision_for", line["goal"])}
    elif action == "emit_report":
        fields = {"title": _optional(data, "title", line["title"])}
    else:
        fields = {"reason": text(data, "reason", "decision")}
    return decision | fields


def _optional(data: dict, key: str, default: str | None = None) -> str | None:
    return default if data.get(key) is None else text(data, key, "decision")


def _check_provenance(
    store: Store, line_id: str, charter: sqlite3.Row, decision: dict,
) -> sqlite3.Row | None:
    """Return the approved report the decision rests on, or None if it needs none."""
    action, report_id = decision["action"], decision["source_report_id"]
    approved = store.conn.execute(
        "SELECT reports.* FROM reports JOIN tasks USING (task_id)"
        " WHERE line_id = ? AND reports.status = 'approved'", (line_id,)
    ).fetchall()
    if action == "follow_up" and not approved:
        if (decision["rule_id"], report_id) != ("goal", None):
            raise CrossCheckError(
                "decision: with no approved reports, follow_up must cite rule_id"
                ' "goal" and a null source_report_id'
            )
        return None
    if action in ("follow_up", "fork_line"):
        rules = {rule["id"] for rule in json.loads(charter["body_json"])["follow_up_rules"]}
        if decision["rule_id"] not in rules:
            raise CrossCheckError(f"decision: the charter has no rule {decision['rule_id']!r}")
    if report_id is None and action in ("escalate", "stop"):
        return None
    source = next((row for row in approved if row["report_id"] == report_id), None)
    if source is None:
        raise CrossCheckError(
            f"decision: source_report_id {report_id} is not an approved report in this line"
        )
    if decision.get("parent_finding_id") is not None:
        findings = json.loads(source["body_json"])["findings"]
        if decision["parent_finding_id"] not in {finding["id"] for finding in findings}:
            raise CrossCheckError(
                f"decision: report {report_id} has no finding {decision['parent_finding_id']}"
            )
    return source


def decide(
    store: Store, now: datetime, *, line_id: str, data: dict, notifier: Notifier,
) -> dict:
    decision_id = new_id("decision")
    # Brief files outlive the transaction only if the commit succeeds.
    with ExitStack() as files, store.transaction():
        line = store.require_open_line(line_id)
        charter = require_active_charter(store, line_id)
        decision = validate_decision(data, line)
        source = _check_provenance(store, line_id, charter, decision)
        outcome = (
            _count_round(store, now, line, decision, source)
            or _apply_brakes(store, now, line, decision)
            or _apply_action(store, now, line, decision, files)
        )
        store.conn.execute(
            "INSERT INTO decisions (decision_id, line_id, action, stop_reason, created_task_id,"
            " forked_line_id, checkin_id, body_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (decision_id, line_id, outcome.action, outcome.stop_reason, outcome.created_task_id,
             outcome.forked_line_id, outcome.checkin_id, json.dumps(decision), format_utc(now)),
        )
        line_status = store.get_line(line_id)["status"]
    for event in outcome.events:
        notifier.send(store, now, **event)
    return {
        "decision_id": decision_id,
        "action": outcome.action,
        "stop_reason": outcome.stop_reason,
        "created_task_id": outcome.created_task_id,
        "forked_line_id": outcome.forked_line_id,
        "fork_status": "pending_approval" if outcome.forked_line_id else None,
        "report_path": outcome.report_path,
        "checkin_id": outcome.checkin_id,
        "line_status": line_status,
    }


def _count_round(
    store: Store, now: datetime, line: sqlite3.Row, decision: dict, source: sqlite3.Row | None,
) -> Outcome | None:
    """Count the source report's round once; stop the line after two empty ones."""
    if source is None or not source["changed"]:
        return None
    line_id, report_id = line["line_id"], source["report_id"]
    if not store.conn.execute(
        "INSERT OR IGNORE INTO counted_rounds (report_id, line_id) VALUES (?, ?)",
        (report_id, line_id),
    ).rowcount:
        return None
    streak = 0 if decision["found_new"] else get_charter(store, line_id)["empty_rounds_streak"] + 1
    stopped = streak >= MAX_EMPTY_ROUNDS
    store.conn.execute(
        "UPDATE charters SET empty_rounds_streak = ?,"
        " rounds_since_checkin = rounds_since_checkin + ? WHERE line_id = ?",
        (streak, 0 if stopped else 1, line_id),
    )
    if not stopped:
        return None
    title = f"Stopped after {streak} empty rounds: {line['title']}"
    summary = f"The last {streak} rounds found nothing new. {decision['rationale']}"
    checkin_id = halt_line(store, now, line_id=line_id, line_status="stopped",
                           kind="empty_rounds", title=title, summary=summary, report_id=report_id)
    event = checkin_needed(line_id, checkin_id, title, summary, report_id=report_id)
    event |= {"event": "line_stopped",
              "recommended_action": "Leave it stopped, or continue it for more rounds."}
    return Outcome("stop", "two_empty_rounds", checkin_id=checkin_id, events=[event])


def _apply_brakes(
    store: Store, now: datetime, line: sqlite3.Row, decision: dict,
) -> Outcome | None:
    """Halt instead of creating more work when a charter limit is reached."""
    if decision["action"] not in CREATING_ACTIONS:
        return None
    line_id, report_id = line["line_id"], decision["source_report_id"]
    charter = active_charter(store, line_id)
    if over_token_limit(charter):
        checkin_id, event = trip_token_limit(store, now, line, report_id=report_id)
        return Outcome("escalate", "limit_tokens", checkin_id=checkin_id, events=[event])
    rounds, cap = charter["rounds_since_checkin"], json.loads(charter["body_json"])["max_rounds"]
    if rounds >= cap:
        title = f"Round limit: {line['title']}"
        summary = f"{rounds} rounds since the last check-in; the charter allows {cap}."
        checkin_id = halt_line(store, now, line_id=line_id, line_status="paused",
                               kind="limit_rounds", title=title, summary=summary,
                               report_id=report_id)
        event = checkin_needed(line_id, checkin_id, title, summary, report_id=report_id)
        return Outcome("escalate", "limit_rounds", checkin_id=checkin_id, events=[event])
    if decision["action"] != "fork_line":
        require_question_room(store, line_id)
    return None


def _apply_action(
    store: Store, now: datetime, line: sqlite3.Row, decision: dict, files: ExitStack,
) -> Outcome:
    action = decision["action"]
    if action in ("follow_up", "synthesize"):
        task_id = insert_task(store, now, line_id=line["line_id"], question=decision["question"],
                              decision_for=decision["decision_for"])
        return Outcome(action, created_task_id=task_id)
    if action == "fork_line":
        return _fork(store, now, line, decision)
    if action == "emit_report":
        return _finish(store, now, line, decision, files)
    return _halt(store, now, line, decision)


def _fork(store: Store, now: datetime, line: sqlite3.Row, decision: dict) -> Outcome:
    child_id, report_id = new_id("line"), decision["source_report_id"]
    store.conn.execute(
        "INSERT INTO lines (line_id, title, goal, status, parent_line_id, parent_report_id,"
        " parent_finding_id, created_at) VALUES (?, ?, ?, 'pending_approval', ?, ?, ?, ?)",
        (child_id, decision["fork_title"], decision["fork_goal"], line["line_id"], report_id,
         decision["parent_finding_id"], format_utc(now)),
    )
    title = f"Approve new line: {decision['fork_title']}"
    summary = f"Goal: {decision['fork_goal']}. Why: {decision['rationale']}"
    checkin_id = open_checkin(store, now, line_id=child_id, kind="fork_approval", title=title,
                              summary=summary, report_id=report_id)
    event = {
        "event": "line_forked", "line_id": child_id, "parent_line_id": line["line_id"],
        "report_id": report_id, "title": title, "summary": summary,
        "recommended_action": "Approve the new line, or drop it.",
        "reply_args": ["checkin", "approve", checkin_id, "--action", "approve"],
    }
    return Outcome("fork_line", "forked", forked_line_id=child_id, checkin_id=checkin_id,
                   events=[event])


def _finish(
    store: Store, now: datetime, line: sqlite3.Row, decision: dict, files: ExitStack,
) -> Outcome:
    line_id = line["line_id"]
    store.conn.execute("UPDATE lines SET status = 'closed' WHERE line_id = ?", (line_id,))
    brief = build_brief(store, line_id, decision["title"])
    markdown = render_brief(brief, goal=line["goal"], rationale=decision["rationale"],
                            created_at=format_utc(now))
    path = store.brief_path(line_id)
    for target, content in ((path, markdown),
                            (path.with_suffix(".json"), json.dumps(brief, indent=2) + "\n")):
        files.enter_context(replaced_file(target, content.encode("utf-8")))
    common = {
        "line_id": line_id, "report_id": decision["source_report_id"],
        "summary": decision["rationale"], "recommended_action": f"Read the brief: {path}",
        "reply_args": ["status", "--line", line_id],
    }
    return Outcome("emit_report", "finished", report_path=str(path), events=[
        {"event": "report_ready", "title": f"Brief ready: {decision['title']}", **common},
        {"event": "line_finished", "title": f"Line finished: {line['title']}", **common},
    ])


def _halt(store: Store, now: datetime, line: sqlite3.Row, decision: dict) -> Outcome:
    """Escalate (pause and wait for an answer) or stop for good."""
    line_id, report_id = line["line_id"], decision["source_report_id"]
    escalating = decision["action"] == "escalate"
    title = f"{'Escalated' if escalating else 'Stopped'}: {line['title']}"
    summary = decision["reason"]
    checkin_id = halt_line(
        store, now, line_id=line_id, line_status="paused" if escalating else "stopped",
        kind="escalation" if escalating else "info", title=title, summary=summary,
        report_id=report_id,
    )
    event = checkin_needed(line_id, checkin_id, title, summary, report_id=report_id)
    if escalating:
        return Outcome("escalate", "escalated", checkin_id=checkin_id, events=[event])
    event |= {"event": "line_stopped", "recommended_action": "Acknowledge that it stopped.",
              "reply_args": ["checkin", "approve", checkin_id, "--action", "approve"]}
    return Outcome("stop", "stopped", checkin_id=checkin_id, events=[event])
