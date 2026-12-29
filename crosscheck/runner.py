"""The autonomous write, review, decide loop over black-box worker commands (E4.4)."""

import json
import math
import shlex
import subprocess
import time

from . import charter as charters
from . import metrics
from .fetcher import fetch, read_verified
from .notify import run_command
from .research import report_submit
from .review import halt_line, latest_review, review_submit
from .util import Refusal, check_object, is_count, parse_json_object

STEPS = {"writer": "write", "reviewer": "review", "planner": "decide"}
AUTHOR, REVIEWER = "run:writer", "run:reviewer"
MAX_RETURNS = 2


class Halt(Exception):
    """The loop is over: carries the stop reason and any result fields to report."""

    def __init__(self, stop_reason, **fields):
        super().__init__(stop_reason)
        self.stop_reason = stop_reason
        self.fields = fields


class WorkerError(Exception):
    """A worker call that cannot be used at all: crash, timeout, bad JSON or ok: false."""

    def __init__(self, message, outcome="failed", output=None):
        super().__init__(message)
        self.outcome = outcome
        self.output = output


def parse_metrics(output):
    """Normalize a worker's metrics. Anything unusable in tokens_out becomes None: fail closed."""
    raw = output.get("metrics") if isinstance(output, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    clean = {key: raw[key] if is_count(raw.get(key)) else 0 for key in ("tokens_in", "tokens_cached")}
    clean["tokens_out"] = raw["tokens_out"] if is_count(raw.get("tokens_out")) else None
    cost = raw.get("cost_usd")
    valid = isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < 1e15
    clean["cost_usd"] = float(cost) if valid and math.isfinite(cost) else None
    for key in ("adapter", "model"):
        clean[key] = raw[key] if isinstance(raw.get(key), str) else ""
    return clean


class Runner:
    def __init__(self, app, line_id, commands, allow_loopback=False, max_steps=30, worker_timeout=30.0):
        self.app = app
        self.line_id = line_id
        self.commands = commands
        self.allow_loopback = allow_loopback
        self.max_steps = max_steps
        self.worker_timeout = worker_timeout
        self.steps = 0
        self.forked = []

    # -- views sent to workers -----------------------------------------------------
    def _sources(self, task):
        if task is None:
            return []
        rows = self.app.all("SELECT * FROM sources WHERE task_id = ? ORDER BY seq", task["task_id"])
        return [
            {
                "source_id": row["source_id"],
                "url": row["url"],
                "final_url": row["final_url"],
                "sha256": row["sha256"],
                "truncated": bool(row["truncated"]),
                "redactions_count": row["redactions_count"],
                "text": read_verified(self.app, row),
            }
            for row in rows
        ]

    @staticmethod
    def _report_view(row):
        if row is None:
            return None
        content = json.loads(row["content"])
        fields = ("question", "answer", "findings", "confidence", "confidence_why", "not_found", "next_task")
        return {
            "report_id": row["report_id"],
            "author": row["author"],
            "status": row["status"],
            "changed": bool(row["changed"]),
            **{key: content[key] for key in fields},
        }

    @staticmethod
    def _review_view(row):
        if row is None:
            return None
        content = json.loads(row["content"])
        return {
            "review_id": row["review_id"],
            "reviewer": row["reviewer"],
            "report_status": row["report_status"],
            "needs_escalation": bool(row["needs_escalation"]),
            "single_source_warnings": json.loads(row["single_source_warnings"]),
            "checks": content["checks"],
            "counter_search_note": content["counter_search_note"],
            "overall_note": content["overall_note"],
            "contradicts_reports": content.get("contradicts_reports") or [],
        }

    # -- halting ---------------------------------------------------------------------
    def _check_runnable(self):
        """Stop cleanly if a human or another process changed the line under us."""
        line = self.app.line(self.line_id)
        if line["status"] == "open" and self.app.active_charter(self.line_id) is not None:
            return
        checkin = self.app.one(
            "SELECT * FROM checkins WHERE line_id = ? AND status = 'open' ORDER BY seq DESC LIMIT 1", self.line_id
        )
        reasons = {
            "limit_rounds": "limit_rounds",
            "limit_tokens": "limit_tokens",
            "empty_rounds": "two_empty_rounds",
            "escalation": "escalated",
            "worker_failed": "worker_failed",
        }
        if line["status"] == "closed":
            raise Halt("finished")
        if line["status"] != "open" and checkin is not None:
            raise Halt(reasons.get(checkin["kind"], "stopped"), checkin_id=checkin["checkin_id"])
        raise Halt("stopped")

    def _fail(self, role, message, task):
        self._check_runnable()
        report_id = None
        task_id = task["task_id"] if task else None
        if task_id:
            report_id = self.app.value(
                "SELECT report_id FROM reports WHERE task_id = ? ORDER BY seq DESC LIMIT 1", task_id
            )
        title = f"Worker failed: {self.app.line(self.line_id)['title']}"
        with self.app.tx():
            checkin_id = halt_line(
                self.app,
                self.line_id,
                "paused",
                "worker_failed",
                title,
                f"The {role} failed: {message}"[:2000],
                task_id=task_id,
                report_id=report_id,
            )
        raise Halt("worker_failed", checkin_id=checkin_id)

    # -- worker calls ------------------------------------------------------------------
    def _invoke(self, role, request):
        """Run one worker process. Returns (parsed output, duration in ms, error or None)."""
        started = time.monotonic()
        output, error = None, None
        try:
            code, stdout = run_command(self.commands[role], request, self.worker_timeout, capture=True)
            try:
                output = parse_json_object(stdout.decode("utf-8"), "worker output")
            except (Refusal, UnicodeDecodeError) as exc:
                error = WorkerError(str(exc))
            if code != 0:
                error = WorkerError(f"exit code {code}", output=output)
            elif output is not None and output.get("ok") is not True:
                detail = output.get("error")
                error = WorkerError(
                    "worker did not report ok: true" + (f" ({detail})" if isinstance(detail, str) else ""),
                    output=output,
                )
        except subprocess.TimeoutExpired:
            error = WorkerError(f"no answer within {self.worker_timeout:g}s", "timeout")
        except (OSError, ValueError) as exc:
            error = WorkerError(f"cannot run command: {exc}")
        return output, int((time.monotonic() - started) * 1000), error

    def _call(self, role, task, report=None, review=None, retry_error=None):
        if self.steps >= self.max_steps:
            raise Halt("max_steps")
        self._check_runnable()
        try:
            sources = self._sources(task)
        except Refusal as exc:
            self._fail(role, str(exc), task)
        line = self.app.line(self.line_id)
        request = {
            "role": role,
            "step": STEPS[role],
            "line": {key: line[key] for key in ("line_id", "title", "goal")},
            "charter": self.app.active_charter(self.line_id),
            "task": {key: task[key] for key in ("task_id", "question", "decision_for")} if task else None,
            "sources": sources,
            "report": self._report_view(report),
            "review": self._review_view(review),
            "retry_error": retry_error,
        }
        self.steps += 1
        output, duration, error = self._invoke(role, request)
        # Budget first: output that broke the token limit is never acted on.
        recorded = metrics.record(
            self.app,
            self.line_id,
            role,
            task_id=task["task_id"] if task else None,
            duration_ms=duration,
            outcome=error.outcome if error else "ok",
            brake=error is None,
            **parse_metrics(output),
        )
        if error:
            self._fail(role, str(error), task)
        if recorded["limit_tripped"]:
            raise Halt("limit_tokens", checkin_id=recorded["checkin_id"])
        return output

    def _attempt(self, role, task, handle, report=None, review=None):
        """Call a worker and apply its output. One refusal is retried; the second in a row fails.

        handle returns None to ask for another call (sources were fetched), else the result.
        """
        refusals, retry_error = 0, None
        while True:
            output = self._call(role, task, report, review, retry_error)
            try:
                result = handle(output)
            except (Refusal, ValueError) as exc:
                refusals += 1
                retry_error = str(exc)
                if refusals >= 2:
                    self._fail(role, f"refused twice: {retry_error}", task)
                continue
            if result is not None:
                return result
            refusals, retry_error = 0, None

    # -- steps -------------------------------------------------------------------------
    def _write(self, task):
        returned = self.app.one(
            "SELECT * FROM reports WHERE task_id = ? AND status = 'returned' ORDER BY seq DESC LIMIT 1",
            task["task_id"],
        )
        review = latest_review(self.app, returned["report_id"]) if returned else None
        fetched = False

        def handle(output):
            nonlocal fetched
            urls, payload = output.get("fetch_urls"), output.get("payload")
            if urls and payload is not None:
                raise Refusal("worker output must not include both fetch_urls and payload")
            if urls:
                if fetched:
                    raise Refusal("fetch_urls was already used for this report: return a payload")
                if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
                    raise Refusal("fetch_urls must be a list of strings")
                for url in urls:
                    fetch(self.app, task["task_id"], url, self.allow_loopback)
                fetched = True
                return None
            changed = output.get("changed", True)
            if not isinstance(changed, bool):
                raise Refusal("worker output: 'changed' must be true or false")
            return report_submit(self.app, task["task_id"], check_object(payload, "payload"), AUTHOR, changed)

        self._attempt("writer", task, handle, returned, review)

    def _review(self, task, report):
        def handle(output):
            return review_submit(self.app, task["task_id"], REVIEWER, check_object(output.get("payload"), "payload"))

        result = self._attempt("reviewer", task, handle, report)
        returns = self.app.task(task["task_id"])["returns_since_checkin"]
        if result["report_status"] == "returned" and returns >= MAX_RETURNS:
            self._fail("writer", f"the report was returned {returns} times by review", task)

    def _decide(self):
        report = self.app.one(
            "SELECT * FROM reports WHERE line_id = ? AND status = 'approved' ORDER BY seq DESC LIMIT 1", self.line_id
        )
        task = self.app.task(report["task_id"]) if report else None
        review = latest_review(self.app, report["report_id"]) if report else None

        def handle(output):
            return charters.decide(self.app, self.line_id, check_object(output.get("payload"), "payload"))

        result = self._attempt("planner", task, handle, report, review)
        if result["forked_line_id"]:
            self.forked.append(result["forked_line_id"])
        if result["stop_reason"]:
            raise Halt(result["stop_reason"], checkin_id=result["checkin_id"], report_path=result["report_path"])

    def _step(self):
        if self.steps >= self.max_steps:
            raise Halt("max_steps")
        self._check_runnable()
        submitted = self.app.one(
            "SELECT r.* FROM reports r JOIN tasks t ON t.task_id = r.task_id"
            " WHERE t.line_id = ? AND t.status = 'open' AND r.status = 'submitted' ORDER BY t.seq LIMIT 1",
            self.line_id,
        )
        if submitted:
            return self._review(self.app.task(submitted["task_id"]), submitted)
        task = self.app.one(
            "SELECT * FROM tasks WHERE line_id = ? AND status = 'open' ORDER BY seq LIMIT 1", self.line_id
        )
        return self._write(task) if task else self._decide()

    def _rounds(self):
        return self.app.value(
            "SELECT COUNT(*) FROM reports WHERE line_id = ? AND round_counted = 1", self.line_id
        )

    def run(self):
        self.app.open_line(self.line_id)
        if self.app.active_charter(self.line_id) is None:
            raise Refusal(f"line {self.line_id} has no active charter")
        rounds_before = self._rounds()
        halt = None
        while halt is None:
            try:
                self._step()
            except Halt as stop:
                halt = stop
        return {
            "line_id": self.line_id,
            "line_status": self.app.line(self.line_id)["status"],
            "rounds_completed": self._rounds() - rounds_before,
            "steps_executed": self.steps,
            "stop_reason": halt.stop_reason,
            "checkin_id": halt.fields.get("checkin_id"),
            "forked_lines": self.forked,
            "report_path": halt.fields.get("report_path"),
            "notifications_sent": self.app.notifications_sent,
        }


def resolve_commands(flags, worker_cmd, env):
    """Role flag, then --worker-cmd, then role env, then CROSSCHECK_WORKER_CMD."""
    commands = {}
    for role in STEPS:
        text = next(
            (
                candidate
                for candidate in (
                    flags.get(role),
                    worker_cmd,
                    env.get(f"CROSSCHECK_{role.upper()}_CMD"),
                    env.get("CROSSCHECK_WORKER_CMD"),
                )
                if candidate and candidate.strip()
            ),
            None,
        )
        if text is None:
            raise Refusal(f"no command for the {role}: pass --{role}-cmd or --worker-cmd")
        try:
            commands[role] = shlex.split(text)
        except ValueError as exc:
            raise Refusal(f"cannot parse the {role} command {text!r}: {exc}")
        if not commands[role]:
            raise Refusal(f"the {role} command is empty")
    return commands
