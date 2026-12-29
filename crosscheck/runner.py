"""The autonomous write -> review -> decide loop over black-box workers.

All progress lives in SQLite, so a run can stop anywhere and the next one picks
up from the same state.
"""

import json
import os
import time

from . import metrics, notify, procs
from . import validate as v
from .brakes import halt
from .decisions import decide
from .fetcher import fetch, read_saved_copy
from .lines import active_charter
from .reports import latest_report, submit_report
from .reviews import latest_review, submit_review
from .validate import Refusal

STEPS = {"writer": "write", "reviewer": "review", "planner": "decide"}


class Halt(Exception):
    """Ends the loop with a run.stop_reason."""

    def __init__(self, reason, checkin_id=None, report_path=None):
        self.reason, self.checkin_id, self.report_path = reason, checkin_id, report_path


# -- worker stdin views --------------------------------------------------
def _task_view(task):
    return task and {k: task[k] for k in ("task_id", "question", "decision_for")}


def _report_view(row):
    return row and {"report_id": row["report_id"], "author": row["author"],
                    "status": row["status"], "changed": bool(row["changed"]),
                    **json.loads(row["body"])}


def _review_view(row):
    return row and {"review_id": row["review_id"], "reviewer": row["reviewer"],
                    "report_status": row["report_status"],
                    "needs_escalation": bool(row["needs_escalation"]),
                    "single_source_warnings": json.loads(row["single_source_warnings"]),
                    **json.loads(row["body"])}


def _source_views(store, task):
    if task is None:
        return []
    return [
        {**{k: s[k] for k in ("source_id", "url", "final_url", "sha256", "redactions_count")},
         "truncated": bool(s["truncated"]), "text": read_saved_copy(store, s)}
        for s in store.all("SELECT * FROM sources WHERE task_id = ? ORDER BY seq", task["task_id"])
    ]


# -- worker stdout -------------------------------------------------------
def _parse_metrics(raw):
    """Metrics from worker stdout. Missing metrics mean tokens_out = None."""
    raw = v.as_object({} if raw is None else raw, "metrics")

    def number(key):
        value = raw.get(key)
        return 0 if value is None else v.integer(value, f"metrics.{key}")

    def label(key):
        value = raw.get(key)
        return "" if value is None else v.any_text(value, f"metrics.{key}")
    out = raw.get("tokens_out")
    return {"tokens_in": number("tokens_in"), "tokens_cached": number("tokens_cached"),
            "tokens_out": None if out is None else v.integer(out, "metrics.tokens_out"),
            "cost_usd": v.cost(raw.get("cost_usd"), "metrics.cost_usd"),
            "adapter": label("adapter"), "model": label("model")}


def _parse_response(role, result):
    """Return (response, metrics, error). A non-None error is a worker failure."""
    usage = _parse_metrics(None)
    if result.status == "timeout":
        return None, usage, result.detail
    try:
        response = v.as_object(
            v.parse_json(result.stdout.decode("utf-8"), "worker stdout"), "worker stdout")
        usage = _parse_metrics(response.get("metrics"))
        if result.status != "ok":
            return None, usage, result.detail
        if response.get("ok") is not True:
            return None, usage, f"worker reported ok: false {response.get('error') or ''}".strip()
        urls = response.get("fetch_urls") if role == "writer" else None
        if urls is not None and not isinstance(urls, list):
            raise Refusal("fetch_urls must be a list")
        if urls and response.get("payload") is not None:
            raise Refusal("worker returned both fetch_urls and payload")
        if not urls and response.get("payload") is None:
            raise Refusal("worker returned no payload")
        return response, usage, None
    except (Refusal, UnicodeDecodeError) as e:
        return None, usage, str(e) if result.status == "ok" else result.detail


class Runner:
    def __init__(self, store, line_id, commands, allow_loopback, max_steps, worker_timeout):
        self.store, self.line_id, self.commands = store, line_id, commands
        self.allow_loopback, self.max_steps = allow_loopback, max_steps
        self.worker_timeout = worker_timeout
        self.steps = self.rounds = 0
        self.forked = []

    # -- halting ---------------------------------------------------------
    def check_running(self):
        """Stop if another process or a human halted the line meanwhile."""
        status = self.store.line(self.line_id)["status"]
        if status == "open" and active_charter(self.store, self.line_id) is not None:
            return
        reason, checkin_id = "finished" if status == "closed" else "stopped", None
        if status == "paused":
            row = self.store.one(
                "SELECT checkin_id, kind FROM checkins WHERE line_id = ? AND status = 'open' AND"
                " kind IN ('limit_rounds','limit_tokens','worker_failed','escalation')"
                " ORDER BY seq DESC LIMIT 1", self.line_id)
            if row:
                checkin_id = row["checkin_id"]
                reason = "escalated" if row["kind"] == "escalation" else row["kind"]
        raise Halt(reason, checkin_id)

    def fail(self, role, task, message):
        """Pause the line for a human. Returns the Halt to raise."""
        self.check_running()
        refs = {"task_id": task["task_id"]} if task else {}
        with self.store.tx() as db:
            line = self.store.open_line(self.line_id)
            if task:  # a human `continue` earns the task a fresh revision
                db.execute("UPDATE tasks SET returns = 0 WHERE task_id = ?", (task["task_id"],))
            checkin_id = halt(self.store, self.line_id, "paused", "worker_failed",
                              f"Worker failed: {line['title']}", f"{role}: {message}", **refs)
        return Halt("worker_failed", checkin_id)

    # -- one worker call -------------------------------------------------
    def call(self, role, task=None, report=None, review=None, error=None):
        self.check_running()
        if self.steps >= self.max_steps:
            raise Halt("max_steps")
        line = self.store.line(self.line_id)
        try:
            sources = _source_views(self.store, task)
        except Refusal as e:
            raise self.fail(role, task, str(e)) from None
        request = {
            "role": role, "step": STEPS[role],
            "line": {k: line[k] for k in ("line_id", "title", "goal")},
            "charter": active_charter(self.store, self.line_id), "task": _task_view(task),
            "sources": sources, "report": _report_view(report), "review": _review_view(review),
            "retry_error": error,
        }
        self.steps += 1
        started = time.monotonic()
        result = procs.run(self.commands[role], json.dumps(request).encode("utf-8"),
                           self.worker_timeout)
        elapsed = int((time.monotonic() - started) * 1000)
        response, usage, problem = _parse_response(role, result)
        halted = None
        if problem is not None:
            # Pause first: a failed call without metrics is a worker failure,
            # not a token-limit trip.
            try:
                halted = self.fail(role, task, problem)
            except Halt as e:
                halted = e
        outcome = "ok" if problem is None else "timeout" if result.status == "timeout" else "failed"
        recorded = metrics.record(self.store, self.line_id, role, duration_ms=elapsed,
                                  task_id=task["task_id"] if task else None, outcome=outcome,
                                  **usage)
        if halted:
            raise halted
        if recorded["limit_tripped"]:
            raise Halt("limit_tokens", recorded["checkin_id"])
        return response

    def attempt(self, role, task, apply, **views):
        """Call a worker and apply its payload, allowing one retry on refusal."""
        error = None
        for _ in range(2):
            response = self.call(role, task, error=error, **views)
            try:
                return apply(response["payload"])
            except Refusal as e:
                self.check_running()
                error = str(e)
        raise self.fail(role, task, f"refused twice: {error}")

    # -- the three steps -------------------------------------------------
    def write(self, task):
        returned = latest_report(self.store, task["task_id"])
        views = {"report": returned,
                 "review": returned and latest_review(self.store, returned["report_id"])}
        task_id, error, failures, fetched = task["task_id"], None, 0, False
        while True:
            response = self.call("writer", task, error=error, **views)
            try:
                if not response.get("fetch_urls"):
                    changed = response.get("changed")
                    submit_report(self.store, task_id, response["payload"], "run:writer",
                                  True if changed is None else changed)
                    return
                if fetched:
                    raise Refusal("fetch_urls was already used for this report; send a payload")
                for i, url in enumerate(response["fetch_urls"]):
                    fetch(self.store, task_id, v.text(url, f"fetch_urls[{i}]"),
                          self.allow_loopback)
                fetched, error, failures = True, None, 0
            except Refusal as e:
                self.check_running()
                error, failures = str(e), failures + 1
                if failures == 2:
                    raise self.fail("writer", task, f"refused twice: {error}") from None

    def review(self, task, report):
        out = self.attempt(
            "reviewer", task,
            lambda payload: submit_review(self.store, task["task_id"], "run:reviewer", payload),
            report=report)
        if out["report_status"] == "returned":
            if self.store.task(task["task_id"])["returns"] >= 2:
                raise self.fail("reviewer", task, "the report was returned twice")

    def decide(self):
        report = self.store.one(
            "SELECT * FROM reports WHERE line_id = ? AND status = 'approved'"
            " ORDER BY seq DESC LIMIT 1", self.line_id)
        task = report and self.store.task(report["task_id"])
        out, counted = self.attempt(
            "planner", task, lambda payload: decide(self.store, self.line_id, payload),
            report=report, review=report and latest_review(self.store, report["report_id"]))
        self.rounds += counted
        if out["forked_line_id"]:
            self.forked.append(out["forked_line_id"])
        if out["stop_reason"]:
            raise Halt(out["stop_reason"], out["checkin_id"], out["report_path"])

    def step(self):
        self.check_running()
        tasks = self.store.all(
            "SELECT * FROM tasks WHERE line_id = ? AND status = 'open' ORDER BY seq", self.line_id)
        for task in tasks:
            report = latest_report(self.store, task["task_id"])
            if report is not None and report["status"] == "submitted":
                return self.review(task, report)
        return self.write(tasks[0]) if tasks else self.decide()

    def run(self):
        try:
            while True:
                self.step()
        except Halt as halted:
            return {
                "line_id": self.line_id, "line_status": self.store.line(self.line_id)["status"],
                "rounds_completed": self.rounds, "steps_executed": self.steps,
                "stop_reason": halted.reason, "checkin_id": halted.checkin_id,
                "forked_lines": self.forked, "report_path": halted.report_path,
                "notifications_sent": self.store.notifier.sent if self.store.notifier else 0,
            }


def _commands(args):
    """Role flag > --worker-cmd > role env > CROSSCHECK_WORKER_CMD."""
    commands = {}
    for role in STEPS:
        command = (getattr(args, f"{role}_cmd") or args.worker_cmd
                   or os.environ.get(f"CROSSCHECK_{role.upper()}_CMD")
                   or os.environ.get("CROSSCHECK_WORKER_CMD"))
        if not command:
            raise Refusal(f"no command for the {role}: pass --worker-cmd or --{role}-cmd")
        try:
            procs.split(command)
        except ValueError as e:
            raise Refusal(f"invalid {role} command {command!r}: {e}") from None
        commands[role] = command
    return commands


def register(cli):
    def handler(store, a):
        v.integer(a.max_steps, "--max-steps", 1)
        v.seconds(a.worker_timeout, "--worker-timeout")
        notify.configure(store, a.notify_cmd, a.notify_timeout)
        store.open_line(a.line_id)
        if active_charter(store, a.line_id) is None:
            raise Refusal(f"line {a.line_id} has no active charter")
        return Runner(store, a.line_id, _commands(a), a.allow_loopback, a.max_steps,
                      a.worker_timeout).run()

    p = cli.command("run", handler, "drive a chartered line until it finishes, stalls or halts")
    p.add_argument("line_id")
    p.add_argument("--worker-cmd", metavar="CMD", help="command used for every role")
    for role in STEPS:
        p.add_argument(f"--{role}-cmd", metavar="CMD", help=f"command for the {role} only")
    p.add_argument("--allow-loopback", action="store_true",
                   help="test only: permit loopback fetches")
    p.add_argument("--max-steps", type=int, default=30, metavar="N", help="worker calls per run")
    p.add_argument("--worker-timeout", type=float, default=30.0, metavar="SEC")
    notify.add_arguments(p)
