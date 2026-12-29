"""Command-line interface: argument parsing, output and exit codes."""

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from . import (
    charters, checkins, commands, decisions, metrics, reviews, runner, schedules, synthesis,
)
from .clock import parse_now
from .errors import CrossCheckError
from .notify import TIMEOUT_SECONDS, Notifier
from .schema import load_json_object
from .store import Store

MAX_BYTE_CAP = 1024**3
MAX_PAUSE_AFTER = 1000
MAX_COUNT = 10**15  # keeps sums of recorded metrics inside SQLite's integers
MAX_TIMEOUT = 86400


def _between(low: int, high: int):
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            number = low - 1
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}")
        return number
    return parse


def _time_of_day(value: str) -> str:
    if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise argparse.ArgumentTypeError("must be a zero-padded 24-hour HH:MM time")
    return value


def _positive(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError("must be an integer of at least 1")
    return number


def _count_or_null(value: str) -> int | None:
    return None if value == "null" else _between(0, MAX_COUNT)(value)


def _number(low: float, high: float, *, above: bool = False):
    """Parse a float in [low, high], or in (low, high] with `above`."""
    def parse(value: str) -> float:
        try:
            number = float(value)
        except ValueError:
            number = float("nan")
        if not low <= number <= high or (above and number == low):
            bounds = f"above {low} and at most {high}" if above else f"from {low} to {high}"
            raise argparse.ArgumentTypeError(f"must be a number {bounds}")
        return number
    return parse


def build_parser() -> argparse.ArgumentParser:
    # SUPPRESS keeps a subparser from overwriting a flag given before it, so the
    # global flags work on either side of the subcommand.
    shared = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    group = shared.add_argument_group("global options")
    group.add_argument("--root", metavar="DIR",
                       help="data directory (default: $CROSSCHECK_ROOT or ./.crosscheck)")
    group.add_argument("--json", action="store_true", help="print one JSON object on stdout")
    group.add_argument("--now", metavar="ISO8601",
                       help="UTC clock override (default: $CROSSCHECK_NOW or current time)")

    def add(subparsers, name: str, help_text: str, handler=None) -> argparse.ArgumentParser:
        parser = subparsers.add_parser(
            name, help=help_text, description=help_text, parents=[shared], allow_abbrev=False
        )
        if handler:
            parser.set_defaults(handler=handler)
        return parser

    def add_group(name: str, help_text: str):
        return add(top, name, help_text).add_subparsers(metavar="ACTION", required=True)

    parser = argparse.ArgumentParser(
        prog="crosscheck", description="Source-verified research runner.",
        parents=[shared], allow_abbrev=False,
    )
    top = parser.add_subparsers(metavar="COMMAND", required=True)

    # `init` has no handler: it is the one command that runs without a store.
    p = add(top, "init", "create or update the data directory")
    p.add_argument("--max-source-bytes", type=_between(1, MAX_BYTE_CAP), metavar="N",
                   help="size cap per saved source (initially 65536)")

    line = add_group("line", "manage lines of questions")
    p = add(line, "create", "open a new line",
            lambda s, now, a: commands.line_create(s, now, title=a.title, goal=a.goal))
    p.add_argument("--title", required=True)
    p.add_argument("--goal", required=True)
    add(line, "list", "list all lines", lambda s, now, a: commands.line_list(s))
    p = add(line, "close", "close a line", lambda s, now, a: commands.line_close(s, a.line_id))
    p.add_argument("line_id", metavar="LINE_ID")

    task = add_group("task", "manage report tasks")
    p = add(task, "create", "add a question to an open line",
            lambda s, now, a: commands.task_create(
                s, now, line_id=a.line, question=a.question,
                decision_for=a.decision_for, author=a.author))
    p.add_argument("--line", required=True, metavar="LINE_ID")
    p.add_argument("--question", required=True)
    p.add_argument("--decision-for", required=True, help="the decision this answer serves")
    p.add_argument("--author", help="default report author")
    p = add(task, "list", "list tasks", lambda s, now, a: commands.task_list(s, a.line))
    p.add_argument("--line", metavar="LINE_ID")
    p = add(task, "show", "show a task with its sources and reports",
            lambda s, now, a: commands.task_show(s, a.task_id))
    p.add_argument("task_id", metavar="TASK_ID")

    p = add(top, "fetch", "fetch a URL into a hash-locked saved copy",
            lambda s, now, a: commands.fetch(
                s, now, task_id=a.task_id, url=a.url,
                allow_loopback=a.allow_loopback, max_bytes=a.max_bytes))
    p.add_argument("task_id", metavar="TASK_ID")
    p.add_argument("url", metavar="URL")
    p.add_argument("--allow-loopback", action="store_true",
                   help="permit loopback addresses (for tests only)")
    p.add_argument("--max-bytes", type=_between(1, MAX_BYTE_CAP), metavar="N",
                   help="size cap for this fetch (default: the stored cap)")

    report = add_group("report", "submit reports")
    p = add(report, "submit", "verify and store a report",
            lambda s, now, a: commands.report_submit(
                s, now, task_id=a.task_id, data=load_json_object(a.report_file),
                author=a.author, changed=a.changed))
    p.add_argument("task_id", metavar="TASK_ID")
    p.add_argument("report_file", metavar="REPORT_JSON")
    p.add_argument("--author", help="overrides the task's author")
    p.add_argument("--changed", action=argparse.BooleanOptionalAction, default=True,
                   help="whether the answer changed since the last report (default: changed)")

    review = add_group("review", "review submitted reports")
    p = add(review, "submit", "approve or return a task's submitted report",
            lambda s, now, a: reviews.review_submit(
                s, now, task_id=a.task_id, reviewer=a.reviewer,
                data=load_json_object(a.review_file), notifier=Notifier()))
    p.add_argument("task_id", metavar="TASK_ID")
    p.add_argument("review_file", metavar="REVIEW_JSON")
    p.add_argument("--reviewer", required=True, help="must differ from the report's author")

    checkin = add_group("checkin", "inspect and resolve check-ins")
    p = add(checkin, "list", "list check-ins, oldest first",
            lambda s, now, a: checkins.checkin_list(s, a.line, a.status))
    p.add_argument("--line", metavar="LINE_ID")
    p.add_argument("--status", choices=("open", "resolved"))
    p = add(checkin, "approve", "resolve an open check-in",
            lambda s, now, a: checkins.checkin_approve(
                s, now, checkin_id=a.checkin_id, action=a.action, note=a.note))
    p.add_argument("checkin_id", metavar="CHECKIN_ID")
    p.add_argument("--action", required=True, choices=("continue", "approve", "drop"))
    p.add_argument("--note")

    synth = add_group("synth", "roll up approved reports")
    p = add(synth, "due", "say whether a line needs a new synthesis",
            lambda s, now, a: synthesis.synth_due(s, a.line_id, a.threshold))
    p.add_argument("line_id", metavar="LINE_ID")
    p.add_argument("--threshold", type=_positive, default=3, metavar="N",
                   help="newly approved reports that make one due (default: 3)")
    p = add(synth, "submit", "verify and store a synthesis",
            lambda s, now, a: synthesis.synth_submit(
                s, now, line_id=a.line_id, author=a.author,
                data=load_json_object(a.synth_file)))
    p.add_argument("line_id", metavar="LINE_ID")
    p.add_argument("synth_file", metavar="SYNTH_JSON")
    p.add_argument("--author", required=True)

    def add_slot_options(p: argparse.ArgumentParser, *, required: bool) -> None:
        def default(value: int) -> str:
            return f" (default: {value})" if required else ""

        p.add_argument("--cadence", required=required, choices=("daily", "weekly", "monthly"))
        p.add_argument("--at", required=required, type=_time_of_day, metavar="HH:MM",
                       help="UTC time of day")
        p.add_argument("--weekday", type=_between(0, 6), metavar="0-6",
                       help="weekly only: 0 is Monday, 6 is Sunday" + default(0))
        p.add_argument("--day", type=_between(1, 28), metavar="1-28",
                       help="monthly only: day of the month" + default(1))

    schedule = add_group("schedule", "manage recurring questions")
    p = add(schedule, "create", "propose a recurring question; it needs approval to run",
            lambda s, now, a: schedules.schedule_create(
                s, now, line_id=a.line, question=a.question, decision_for=a.decision_for,
                cadence=a.cadence, at=a.at, weekday=a.weekday, day=a.day,
                pause_after=a.pause_after))
    p.add_argument("--line", required=True, metavar="LINE_ID")
    p.add_argument("--question", required=True)
    p.add_argument("--decision-for", required=True, help="the decision this answer serves")
    add_slot_options(p, required=True)
    p.add_argument("--pause-after", type=_between(1, MAX_PAUSE_AFTER), default=3, metavar="N",
                   help="unanswered decisions in a row that pause it (default: 3)")
    p = add(schedule, "approve", "activate a schedule that is pending approval",
            lambda s, now, a: schedules.schedule_approve(s, now, a.schedule_id))
    p.add_argument("schedule_id", metavar="SCHEDULE_ID")
    p = add(schedule, "update", "change a schedule; it then needs approval again",
            lambda s, now, a: schedules.schedule_update(
                s, now, schedule_id=a.schedule_id, question=a.question, cadence=a.cadence,
                at=a.at, weekday=a.weekday, day=a.day))
    p.add_argument("schedule_id", metavar="SCHEDULE_ID")
    p.add_argument("--question")
    add_slot_options(p, required=False)
    p = add(schedule, "pause", "pause an active schedule",
            lambda s, now, a: schedules.schedule_pause(s, a.schedule_id, a.reason))
    p.add_argument("schedule_id", metavar="SCHEDULE_ID")
    p.add_argument("--reason", default="manual", help="(default: manual)")
    p = add(schedule, "resume", "resume a paused schedule from its next slot",
            lambda s, now, a: schedules.schedule_resume(s, now, a.schedule_id))
    p.add_argument("schedule_id", metavar="SCHEDULE_ID")
    p = add(schedule, "list", "list schedules",
            lambda s, now, a: schedules.schedule_list(s, a.line))
    p.add_argument("--line", metavar="LINE_ID")

    add(top, "tick", "create tasks for schedules that are due",
        lambda s, now, a: schedules.tick(s, now))

    charter = add_group("charter", "manage the contract for running a line on its own")
    p = add(charter, "set", "propose or change a charter; it needs approval to take effect",
            lambda s, now, a: charters.charter_set(s, a.line_id, load_json_object(a.charter_file)))
    p.add_argument("line_id", metavar="LINE_ID")
    p.add_argument("charter_file", metavar="CHARTER_JSON")
    for name, help_text, function in (
        ("approve", "activate a pending or paused charter", charters.charter_approve),
        ("show", "show a charter and its counters", charters.charter_show),
        ("pause", "suspend an active charter", charters.charter_pause),
    ):
        p = add(charter, name, help_text,
                lambda s, now, a, function=function: function(s, a.line_id))
        p.add_argument("line_id", metavar="LINE_ID")

    def add_notify_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--notify-cmd", metavar="CMD",
                       help="alert command (default: $CROSSCHECK_NOTIFY_CMD)")
        p.add_argument("--notify-timeout", type=_number(0, MAX_TIMEOUT, above=True),
                       metavar="SEC", help=f"(default: {TIMEOUT_SECONDS:g})")

    p = add(top, "decide", "apply a decision to a chartered line",
            lambda s, now, a: decisions.decide(
                s, now, line_id=a.line_id, data=load_json_object(a.decision_file),
                notifier=Notifier(a.notify_cmd, a.notify_timeout)))
    p.add_argument("line_id", metavar="LINE_ID")
    p.add_argument("decision_file", metavar="DECISION_JSON")
    add_notify_options(p)

    tokens = add_group("tokens", "record token usage")
    p = add(tokens, "record", "record one agent call; may trip the charter's token limit",
            lambda s, now, a: metrics.tokens_record(
                s, now, line_id=a.line, role=a.role, task_id=a.task, tokens_in=a.tokens_in,
                tokens_out=a.tokens_out, tokens_cached=a.tokens_cached,
                duration_ms=a.duration_ms, cost_usd=a.cost_usd, adapter=a.adapter,
                model=a.model, outcome=a.outcome,
                notifier=Notifier(a.notify_cmd, a.notify_timeout)))
    p.add_argument("--line", required=True, metavar="LINE_ID")
    p.add_argument("--role", required=True, choices=metrics.ROLES)
    p.add_argument("--task", metavar="TASK_ID")
    p.add_argument("--tokens-out", type=_count_or_null, metavar="N|null",
                   help="null or omitted means unknown, which halts a chartered line")
    for flag in ("--tokens-in", "--tokens-cached", "--duration-ms"):
        p.add_argument(flag, type=_between(0, MAX_COUNT), default=0, metavar="N")
    p.add_argument("--cost-usd", type=_number(0, MAX_COUNT), metavar="F")
    for flag in ("--adapter", "--model", "--outcome"):
        p.add_argument(flag, default="")
    add_notify_options(p)

    p = add(top, "metrics", "total time, tokens and cost, by role and by task",
            lambda s, now, a: metrics.metrics(s, a.line))
    p.add_argument("--line", metavar="LINE_ID")
    p = add(top, "status", "summarize lines, open check-ins and active schedules",
            lambda s, now, a: metrics.status(s, a.line))
    p.add_argument("--line", metavar="LINE_ID")

    p = add(top, "run", "work a chartered line with agent commands until it halts",
            lambda s, now, a: runner.run(
                s, lambda: _now(a), line_id=a.line_id,
                commands=runner.resolve_commands(
                    {role: getattr(a, f"{role}_cmd") for role in runner.STEPS}, a.worker_cmd),
                notifier=Notifier(a.notify_cmd, a.notify_timeout),
                allow_loopback=a.allow_loopback, max_steps=a.max_steps,
                worker_timeout=a.worker_timeout))
    p.add_argument("line_id", metavar="LINE_ID")
    p.add_argument("--worker-cmd", metavar="CMD",
                   help="command for every role (default: $CROSSCHECK_WORKER_CMD)")
    for role in runner.STEPS:
        p.add_argument(f"--{role}-cmd", metavar="CMD",
                       help=f"overrides --worker-cmd (default: $CROSSCHECK_{role.upper()}_CMD)")
    p.add_argument("--allow-loopback", action="store_true",
                   help="let workers fetch loopback addresses (for tests only)")
    p.add_argument("--max-steps", type=_positive, default=30, metavar="N",
                   help="worker calls before stopping (default: 30)")
    p.add_argument("--worker-timeout", type=_number(0, MAX_TIMEOUT, above=True), default=30.0,
                   metavar="SEC", help="(default: 30)")
    add_notify_options(p)
    return parser


def _resolve_root(args: argparse.Namespace) -> Path:
    root = getattr(args, "root", None)
    if root is None:
        root = os.environ.get("CROSSCHECK_ROOT") or ".crosscheck"
    if not root:
        raise CrossCheckError("--root must not be empty")
    return Path(root).resolve()


def _now(args: argparse.Namespace) -> datetime:
    return parse_now(getattr(args, "now", os.environ.get("CROSSCHECK_NOW") or None))


def _run(args: argparse.Namespace) -> dict:
    now = _now(args)
    root = _resolve_root(args)
    if not hasattr(args, "handler"):
        cap = Store.initialize(root, args.max_source_bytes)
        return {"root": str(root), "db_path": str(Store.db_path(root)), "max_source_bytes": cap}
    with Store.open(root) as store:
        return args.handler(store, now, args)


def _print_human(result: dict) -> None:
    for key, value in result.items():
        if isinstance(value, list):
            print(f"{key}: {len(value)}")
            for item in value:
                if not isinstance(item, dict):
                    print(f"  - {_plain(item)}")
                    continue
                print("  - " + "\n    ".join(f"{k}: {_plain(v)}" for k, v in item.items()))
        elif isinstance(value, dict):
            print(f"{key}:")
            for k, v in value.items():
                print(f"  {k}: {_plain(v)}")
        else:
            print(f"{key}: {_plain(value)}")


def _plain(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = _run(args)
    except (CrossCheckError, sqlite3.Error, OSError, OverflowError, UnicodeError) as exc:
        print(f"crosscheck: error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result))
    else:
        _print_human(result)
    return 0
