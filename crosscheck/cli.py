"""Command-line interface: argument parsing, output and exit codes."""

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from . import checkins, commands, reviews, schedules, synthesis
from .clock import parse_now
from .errors import CrossCheckError
from .store import Store

MAX_BYTE_CAP = 1024**3
MAX_PAUSE_AFTER = 1000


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
                s, now, task_id=a.task_id, report_file=a.report_file,
                author=a.author, changed=a.changed))
    p.add_argument("task_id", metavar="TASK_ID")
    p.add_argument("report_file", metavar="REPORT_JSON")
    p.add_argument("--author", help="overrides the task's author")
    p.add_argument("--changed", action=argparse.BooleanOptionalAction, default=True,
                   help="whether the answer changed since the last report (default: changed)")

    review = add_group("review", "review submitted reports")
    p = add(review, "submit", "approve or return a task's submitted report",
            lambda s, now, a: reviews.review_submit(
                s, now, task_id=a.task_id, reviewer=a.reviewer, review_file=a.review_file))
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
                s, now, line_id=a.line_id, author=a.author, synth_file=a.synth_file))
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
    return parser


def _resolve_root(args: argparse.Namespace) -> Path:
    root = getattr(args, "root", None)
    if root is None:
        root = os.environ.get("CROSSCHECK_ROOT") or ".crosscheck"
    if not root:
        raise CrossCheckError("--root must not be empty")
    return Path(root).resolve()


def _run(args: argparse.Namespace) -> dict:
    now = parse_now(getattr(args, "now", os.environ.get("CROSSCHECK_NOW") or None))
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
