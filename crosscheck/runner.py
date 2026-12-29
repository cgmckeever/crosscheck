"""The autonomous loop: drive agent commands through write, review and decide.

Workers only ever propose. Everything they return goes through the same checks as
the matching manual command, and all progress is in the database, so a run can stop
anywhere and a later one picks up from there.
"""

import hashlib
import json
import math
import os
import shlex
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from .charters import active_charter, require_active_charter
from .checkins import halt_line
from .commands import fetch, report_submit
from .decisions import decide
from .errors import CrossCheckError
from .metrics import tokens_record
from .notify import Notifier, checkin_needed
from .process import run_command
from .reviews import review_submit
from .scrub import scrub
from .store import Store

STEPS = {"writer": "write", "reviewer": "review", "planner": "decide"}
MAX_ATTEMPTS = 2  # refusals in a row, or returned reports on one task
MAX_METRIC = 10**15
STDERR_TAIL = 300
# What submitting worker output can raise. The last two are values SQLite or UTF-8
# cannot hold, such as lone surrogates.
REFUSALS = (CrossCheckError, OverflowError, UnicodeError)


class Halt(Exception):
    """Ends the run cleanly. Whatever caused it is already stored."""

    def __init__(self, stop_reason: str, *, checkin_id: str | None = None,
                 report_path: str | None = None):
        super().__init__(stop_reason)
        self.stop_reason = stop_reason
        self.checkin_id = checkin_id
        self.report_path = report_path


@dataclass
class Reply:
    """One finished worker call. `usage` is what to record for it."""

    role: str
    task_id: str | None
    usage: dict
    output: dict
    recorded: bool = False


def resolve_commands(role_flags: dict[str, str | None], worker_flag: str | None,
                     ) -> dict[str, list[str]]:
    """Pick and parse each role's command, refusing if any role has none.

    All roles are checked up front, so a run never does half its work and then
    fails on a missing setting.
    """
    commands = {}
    for role in STEPS:
        candidates = (role_flags[role], worker_flag,
                      os.environ.get(f"CROSSCHECK_{role.upper()}_CMD"),
                      os.environ.get("CROSSCHECK_WORKER_CMD"))
        command = next((c for c in candidates if c and c.strip()), None)
        if command is None:
            raise CrossCheckError(f"no {role} command: pass --{role}-cmd or --worker-cmd")
        try:
            commands[role] = shlex.split(command)
        except ValueError as exc:
            raise CrossCheckError(f"cannot parse the {role} command: {exc}") from None
    return commands


def run(
    store: Store, clock: Callable[[], datetime], *, line_id: str,
    commands: dict[str, list[str]], notifier: Notifier, allow_loopback: bool, max_steps: int,
    worker_timeout: float,
) -> dict:
    store.require_open_line(line_id)
    require_active_charter(store, line_id)
    return _Run(store, clock, line_id, commands, notifier, allow_loopback, max_steps,
                worker_timeout).execute()


def _parse_metrics(raw) -> dict:
    """Read a worker's `metrics`. Unreported output tokens stay None and fail closed."""
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise CrossCheckError("`metrics` must be an object")
    usage = {}
    for key, default in (("tokens_in", 0), ("tokens_out", None), ("tokens_cached", 0)):
        value = usage[key] = default if raw.get(key) is None else raw[key]
        if value is not None and (type(value) is not int or not 0 <= value <= MAX_METRIC):
            raise CrossCheckError(f"metrics: `{key}` must be a non-negative integer")
    cost = usage["cost_usd"] = raw.get("cost_usd")
    if cost is not None and (
        type(cost) not in (int, float) or not math.isfinite(cost) or not 0 <= cost <= MAX_METRIC
    ):
        raise CrossCheckError("metrics: `cost_usd` must be a non-negative number")
    for key in ("adapter", "model"):
        value = usage[key] = "" if raw.get(key) is None else raw[key]
        if not isinstance(value, str) or not value.isprintable():
            raise CrossCheckError(f"metrics: `{key}` must be a one-line string")
    return usage


def _payload(output: dict) -> dict:
    payload = output.get("payload")
    if not isinstance(payload, dict):
        raise CrossCheckError("the output needs a `payload` object")
    return payload


class _Run:
    def __init__(self, store, clock, line_id, commands, notifier, allow_loopback, max_steps,
                 worker_timeout):
        self.store: Store = store
        self.clock = clock
        self.line_id = line_id
        self.commands = commands
        self.notifier = notifier
        self.allow_loopback = allow_loopback
        self.max_steps = max_steps
        self.worker_timeout = worker_timeout
        self.steps = 0
        self.forked_lines: list[str] = []

    def execute(self) -> dict:
        rounds_before = self._rounds()
        try:
            while True:
                self._require_runnable()
                self._step()
        except Halt as halt:
            return {
                "line_id": self.line_id,
                "line_status": self.store.get_line(self.line_id)["status"],
                "rounds_completed": self._rounds() - rounds_before,
                "steps_executed": self.steps,
                "stop_reason": halt.stop_reason,
                "checkin_id": halt.checkin_id,
                "forked_lines": self.forked_lines,
                "report_path": halt.report_path,
                "notifications_sent": self.notifier.sent,
            }

    def _rounds(self) -> int:
        return self._one("SELECT count(*) AS n FROM counted_rounds WHERE line_id = ?",
                         self.line_id)["n"]

    def _one(self, query: str, *values) -> sqlite3.Row | None:
        return self.store.conn.execute(query, values).fetchone()

    def _runnable(self) -> bool:
        return (self.store.get_line(self.line_id)["status"] == "open"
                and active_charter(self.store, self.line_id) is not None)

    def _require_runnable(self) -> None:
        """Yield to an operator who halted the line or its charter during the run."""
        if not self._runnable():
            raise Halt("stopped")

    def _step(self) -> None:
        oldest = ("SELECT * FROM tasks WHERE line_id = ? AND status = 'open' AND {} EXISTS"
                  " (SELECT 1 FROM reports WHERE reports.task_id = tasks.task_id"
                  " AND reports.status = 'submitted') ORDER BY seq LIMIT 1")
        if task := self._one(oldest.format(""), self.line_id):
            self._review(task)
        elif task := self._one(oldest.format("NOT"), self.line_id):
            self._write(task)
        else:
            self._decide()

    # Steps

    def _write(self, task: sqlite3.Row) -> None:
        returned = self._latest_report(task["task_id"])
        fetched, refusals, error = False, 0, None
        while True:
            reply = self._call("writer", task, returned, error)
            try:
                if reply.output.get("fetch_urls"):
                    if fetched:
                        raise CrossCheckError("sources were already fetched; return a `payload`")
                    self._fetch(task, reply)
                    fetched, refusals, error = True, 0, None
                    continue
                changed = reply.output.get("changed", True)
                if not isinstance(changed, bool):
                    raise CrossCheckError("`changed` must be true or false")
                report_submit(self.store, self.clock(), task_id=task["task_id"],
                              data=_payload(reply.output), author="run:writer", changed=changed)
            except REFUSALS as exc:
                refusals, error = refusals + 1, str(exc)
                self._refused(reply, refusals, error)
            else:
                return self._record(reply)

    def _fetch(self, task: sqlite3.Row, reply: Reply) -> None:
        urls = reply.output["fetch_urls"]
        if reply.output.get("payload") is not None:
            raise CrossCheckError("return either `fetch_urls` or `payload`, not both")
        if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
            raise CrossCheckError("`fetch_urls` must be a list of strings")
        self._record(reply)
        for url in urls:
            fetch(self.store, self.clock(), task_id=task["task_id"], url=url,
                  allow_loopback=self.allow_loopback, max_bytes=None)

    def _review(self, task: sqlite3.Row) -> None:
        report = self._latest_report(task["task_id"])
        refusals, error = 0, None
        while True:
            reply = self._call("reviewer", task, report, error)
            try:
                result = review_submit(
                    self.store, self.clock(), task_id=task["task_id"], reviewer="run:reviewer",
                    data=_payload(reply.output), notifier=self.notifier)
                break
            except REFUSALS as exc:
                refusals, error = refusals + 1, str(exc)
                self._refused(reply, refusals, error)
        returns = self._one("SELECT count(*) AS n FROM reports WHERE task_id = ?"
                            " AND status = 'returned'", task["task_id"])["n"]
        if result["report_status"] == "returned" and returns >= MAX_ATTEMPTS:
            self._fail(reply, f"The reviewer has returned {returns} reports on this task.")
        self._record(reply)

    def _decide(self) -> None:
        report = self._one(
            "SELECT reports.* FROM reports JOIN tasks USING (task_id) WHERE line_id = ?"
            " AND reports.status = 'approved' ORDER BY reports.seq DESC LIMIT 1", self.line_id)
        task = report and self.store.get_task(report["task_id"])
        refusals, error = 0, None
        while True:
            reply = self._call("planner", task, report, error)
            # Recorded before it is applied: a decision that is over budget or hides
            # its cost must not create work or close the line.
            self._record(reply)
            try:
                result = decide(self.store, self.clock(), line_id=self.line_id,
                                data=_payload(reply.output), notifier=self.notifier)
                break
            except REFUSALS as exc:
                refusals, error = refusals + 1, str(exc)
                self._refused(reply, refusals, error)
        if result["forked_line_id"]:
            self.forked_lines.append(result["forked_line_id"])
        if result["stop_reason"]:
            raise Halt(result["stop_reason"], checkin_id=result["checkin_id"],
                       report_path=result["report_path"])

    # Worker calls

    def _call(self, role: str, task: sqlite3.Row | None, report: sqlite3.Row | None,
              retry_error: str | None) -> Reply:
        """Run one worker and parse its output. An unusable reply ends the run."""
        if self.steps >= self.max_steps:
            raise Halt("max_steps")
        self._require_runnable()
        request = json.dumps(self._request(role, task, report, retry_error)).encode("utf-8")
        self.steps += 1
        started = time.monotonic()
        result = run_command(self.commands[role], request, self.worker_timeout, capture=True)
        usage = {"duration_ms": int((time.monotonic() - started) * 1000),
                 "outcome": result.status}
        # Planner calls serve the line, not the task they look back on.
        task_id = task["task_id"] if task and role != "planner" else None
        reply = Reply(role, task_id, usage, {})
        if result.status == "timeout":
            self._fail(reply, f"It ran longer than {self.worker_timeout:g} seconds.")
        try:
            output = json.loads(result.stdout)
            if not isinstance(output, dict):
                raise ValueError("not an object")
            usage |= _parse_metrics(output.get("metrics"))
        except (ValueError, RecursionError, CrossCheckError) as exc:
            problem = f"Its output is not usable JSON: {exc}."
        else:
            problem = None if output.get("ok") is True else "It did not report `ok: true`."
            reply.output = output
        if result.status == "failed":
            code = "could not start" if result.exit_code is None else (
                f"exited with code {result.exit_code}")
            problem = f"It {code}."
        if problem:
            usage["outcome"] = "failed"
            stderr = scrub(result.stderr.decode("utf-8", "replace"), truncated=False)[0].strip()
            self._fail(reply, f"{problem} {stderr[-STDERR_TAIL:]}".strip())
        return reply

    def _record(self, reply: Reply) -> None:
        """Log the call once, halting if that trips the token limit."""
        if reply.recorded:
            return
        reply.recorded = True
        result = tokens_record(self.store, self.clock(), line_id=self.line_id, role=reply.role,
                               task_id=reply.task_id, notifier=self.notifier, **reply.usage)
        if result["limit_tripped"]:
            raise Halt("limit_tokens", checkin_id=result["checkin_id"])

    def _refused(self, reply: Reply, refusals: int, error: str) -> None:
        """Allow one retry; the second refusal in a row is a failure."""
        if refusals >= MAX_ATTEMPTS:
            self._fail(reply, f"Its output was refused {refusals} times in a row. Last: {error}")
        self._record(reply)

    def _fail(self, reply: Reply, problem: str) -> None:
        """Pause the line for a failed worker and end the run."""
        event = None
        # It may quote worker output holding characters that cannot be stored.
        problem = problem.encode("utf-8", "replace").decode("utf-8")
        with self.store.transaction():
            line = self.store.get_line(self.line_id)
            if self._runnable():
                title = f"The {reply.role} failed: {line['title']}"
                checkin_id = halt_line(
                    self.store, self.clock(), line_id=self.line_id, line_status="paused",
                    kind="worker_failed", title=title, summary=problem, task_id=reply.task_id)
                event = checkin_needed(self.line_id, checkin_id, title, problem,
                                       task_id=reply.task_id)
        # The line is halted by now, so missing usage cannot open a second check-in.
        self._record(reply)
        if event is None:
            raise Halt("stopped")
        self.notifier.send(self.store, self.clock(), **event)
        raise Halt("worker_failed", checkin_id=checkin_id)

    # Worker input

    def _latest_report(self, task_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM reports WHERE task_id = ? ORDER BY seq DESC LIMIT 1",
                         task_id)

    def _request(self, role: str, task: sqlite3.Row | None, report: sqlite3.Row | None,
                 retry_error: str | None) -> dict:
        line = self.store.get_line(self.line_id)
        charter = require_active_charter(self.store, self.line_id)
        review = report and self._one(
            "SELECT * FROM reviews WHERE report_id = ? ORDER BY seq DESC LIMIT 1",
            report["report_id"])
        return {
            "role": role,
            "step": STEPS[role],
            "line": {key: line[key] for key in ("line_id", "title", "goal")},
            "charter": json.loads(charter["body_json"]),
            "task": task and {key: task[key] for key in ("task_id", "question", "decision_for")},
            "sources": self._sources(task["task_id"]) if task else [],
            "report": report and {
                "report_id": report["report_id"],
                "author": report["author"],
                "status": report["status"],
                "changed": bool(report["changed"]),
                **json.loads(report["body_json"]),
            },
            "review": review and {
                "review_id": review["review_id"],
                "reviewer": review["reviewer"],
                "report_status": review["report_status"],
                "needs_escalation": bool(review["needs_escalation"]),
                "single_source_warnings": json.loads(review["single_source_warnings_json"]),
                **json.loads(review["body_json"]),
            },
            "retry_error": retry_error,
        }

    def _sources(self, task_id: str) -> list[dict]:
        """The task's saved copies, leaving out any that no longer match their hash."""
        sources = []
        for row in self.store.conn.execute(
            "SELECT * FROM sources WHERE task_id = ? ORDER BY seq", (task_id,)
        ):
            try:
                saved = self.store.source_path(row["source_id"]).read_bytes()
            except OSError:
                continue
            if hashlib.sha256(saved).hexdigest() != row["sha256"]:
                continue
            sources.append({
                **{key: row[key] for key in ("source_id", "url", "final_url", "sha256")},
                "truncated": bool(row["truncated"]),
                "redactions_count": row["redactions_count"],
                "text": saved.decode("utf-8"),
            })
        return sources
