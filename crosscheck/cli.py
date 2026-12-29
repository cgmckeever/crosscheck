"""Command line interface: argument parsing, exit codes and output."""

import argparse
import json
import math
import os
import sqlite3
import sys

from . import __version__, charter, fetcher, metrics, research, review, runner, schedules
from .store import App
from .util import MAX_INT, Refusal, is_count, load_json_file

EXIT_CODES = """\
exit codes: 0 success, including clean halts such as limit_rounds or escalated;
1 refused, with nothing changed; 2 command line error.
Data directory: --root, else CROSSCHECK_ROOT, else ./.crosscheck
"""


# -- argument types ----------------------------------------------------------------
def count(minimum):
    def parse(text):
        value = int(text)
        if not is_count(value, minimum):
            raise argparse.ArgumentTypeError(f"must be a whole number from {minimum} to {MAX_INT}")
        return value

    parse.__name__ = "whole number"
    return parse


def tokens_or_null(text):
    return None if text.strip().lower() == "null" else count(0)(text)


tokens_or_null.__name__ = "whole number or null"


def number(minimum, exclusive=False):
    def parse(text):
        value = float(text)
        if not math.isfinite(value) or value > 1e9 or value < minimum or (exclusive and value == minimum):
            raise argparse.ArgumentTypeError(f"must be a number {'above' if exclusive else 'of at least'} {minimum}")
        return value

    parse.__name__ = "number"
    return parse


# -- parser ------------------------------------------------------------------------
def build_parser():
    # SUPPRESS keeps a subcommand's unset copy from overwriting a flag given before it.
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    shared = common.add_argument_group("global options (before or after the subcommand)")
    shared.add_argument("--root", metavar="DIR", help="data directory")
    shared.add_argument("--json", action="store_true", help="print one JSON object")
    shared.add_argument("--now", metavar="ISO8601", help="use this time as the clock (needs a timezone)")

    notifier = argparse.ArgumentParser(add_help=False)
    notifier.add_argument("--notify-cmd", metavar="CMD", help="command that receives event JSON on stdin")
    notifier.add_argument("--notify-timeout", type=number(0, True), default=5.0, metavar="SEC", help="default 5")

    parser = argparse.ArgumentParser(
        prog="crosscheck",
        description="Self-driving, source-verified research runner.",
        epilog=EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"crosscheck {__version__}")
    top = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(group, name, text, handler, *parents):
        sub = group.add_parser(name, help=text, description=text, parents=[common, *parents], allow_abbrev=False)
        sub.set_defaults(handler=handler)
        return sub

    def group(name, text):
        sub = top.add_parser(name, help=text, description=text, parents=[common], allow_abbrev=False)
        return sub.add_subparsers(dest="subcommand", required=True, metavar="SUBCOMMAND")

    p = command(top, "init", "Create the data directory (safe to repeat)", None)
    p.add_argument("--max-source-bytes", type=count(1), metavar="N", help="size cap for saved copies")

    # lines, tasks, fetch, reports
    g = group("line", "Manage lines of questions")
    p = command(g, "create", "Open a new line", lambda app, a: research.line_create(app, a.title, a.goal))
    p.add_argument("--title", required=True)
    p.add_argument("--goal", required=True)
    command(g, "list", "List all lines", lambda app, a: research.line_list(app))
    p = command(g, "close", "Close a line", lambda app, a: research.line_close(app, a.line_id))
    p.add_argument("line_id")

    g = group("task", "Manage report tasks")
    p = command(
        g,
        "create",
        "Ask one question on an open line",
        lambda app, a: research.task_create(app, a.line, a.question, a.decision_for, a.author),
    )
    p.add_argument("--line", required=True)
    p.add_argument("--question", required=True)
    p.add_argument("--decision-for", required=True, help="the decision this answer serves")
    p.add_argument("--author")
    p = command(g, "list", "List tasks", lambda app, a: research.task_list(app, a.line))
    p.add_argument("--line")
    p = command(g, "show", "Show a task with its sources and reports", lambda app, a: research.task_show(app, a.task_id))
    p.add_argument("task_id")

    p = command(
        top,
        "fetch",
        "Fetch a URL into a hash-locked saved copy",
        lambda app, a: fetcher.fetch(app, a.task_id, a.url, a.allow_loopback, a.max_bytes),
    )
    p.add_argument("task_id")
    p.add_argument("url")
    p.add_argument("--allow-loopback", action="store_true", help="tests only: permit loopback addresses")
    p.add_argument("--max-bytes", type=count(1), metavar="N", help="override the stored size cap")

    g = group("report", "Submit reports")
    p = command(
        g,
        "submit",
        "Verify and submit a report",
        lambda app, a: research.report_submit(
            app, a.task_id, load_json_file(a.file, "report"), a.author, a.changed
        ),
    )
    p.add_argument("task_id")
    p.add_argument("file", metavar="report.json")
    p.add_argument("--author", help="defaults to the task's author")
    p.add_argument("--changed", action=argparse.BooleanOptionalAction, default=True, help="did anything change?")

    # review, check-ins, synthesis
    g = group("review", "Source-Checker reviews")
    p = command(
        g,
        "submit",
        "Review a submitted report",
        lambda app, a: review.review_submit(app, a.task_id, a.reviewer, load_json_file(a.file, "review")),
    )
    p.add_argument("task_id")
    p.add_argument("file", metavar="review.json")
    p.add_argument("--reviewer", required=True, help="must differ from the author")

    g = group("checkin", "Human decisions and notices")
    p = command(g, "list", "List check-ins", lambda app, a: review.checkin_list(app, a.line, a.status))
    p.add_argument("--line")
    p.add_argument("--status", choices=("open", "resolved"))
    p = command(
        g,
        "approve",
        "Resolve a check-in",
        lambda app, a: review.checkin_approve(app, a.checkin_id, a.action, a.note),
    )
    p.add_argument("checkin_id")
    p.add_argument("--action", required=True, choices=("continue", "approve", "drop"))
    p.add_argument("--note")

    g = group("synth", "Synthesis over approved reports")
    p = command(g, "due", "Is a synthesis due?", lambda app, a: review.synth_due(app, a.line_id, a.threshold))
    p.add_argument("line_id")
    p.add_argument("--threshold", type=count(1), default=3, metavar="N", help="default 3")
    p = command(
        g,
        "submit",
        "Verify and store a synthesis",
        lambda app, a: review.synth_submit(app, a.line_id, a.author, load_json_file(a.file, "synthesis")),
    )
    p.add_argument("line_id")
    p.add_argument("file", metavar="synth.json")
    p.add_argument("--author", required=True)

    # schedules
    def timing(p, required):
        p.add_argument("--cadence", required=required, choices=("daily", "weekly", "monthly"))
        p.add_argument("--at", required=required, metavar="HH:MM", help="UTC, 24h")
        p.add_argument("--weekday", type=int, metavar="0-6", help="weekly only, 0 is Monday (default 0)")
        p.add_argument("--day", type=int, metavar="1-28", help="monthly only (default 1)")

    g = group("schedule", "Recurring questions")
    p = command(
        g,
        "create",
        "Propose a schedule",
        lambda app, a: schedules.create(
            app, a.line, a.question, a.decision_for, a.cadence, a.at, a.weekday, a.day, a.pause_after
        ),
    )
    p.add_argument("--line", required=True)
    p.add_argument("--question", required=True)
    p.add_argument("--decision-for", required=True)
    timing(p, True)
    p.add_argument("--pause-after", type=count(1), default=3, metavar="N", help="unanswered decisions (default 3)")
    p = command(g, "approve", "Activate a pending schedule", lambda app, a: schedules.approve(app, a.schedule_id))
    p.add_argument("schedule_id")
    p = command(
        g,
        "update",
        "Change a schedule (needs approval again)",
        lambda app, a: schedules.update(app, a.schedule_id, a.question, a.cadence, a.at, a.weekday, a.day),
    )
    p.add_argument("schedule_id")
    p.add_argument("--question")
    timing(p, False)
    p = command(g, "pause", "Pause a schedule", lambda app, a: schedules.pause(app, a.schedule_id, a.reason))
    p.add_argument("schedule_id")
    p.add_argument("--reason", default="manual")
    p = command(g, "resume", "Resume a paused schedule", lambda app, a: schedules.resume(app, a.schedule_id))
    p.add_argument("schedule_id")
    p = command(g, "list", "List schedules", lambda app, a: schedules.list_all(app, a.line))
    p.add_argument("--line")
    command(top, "tick", "Create tasks for every schedule that is due", lambda app, a: schedules.tick(app))

    # charters, decisions, run
    g = group("charter", "Rules and limits for an autonomous line")
    p = command(
        g,
        "set",
        "Set or change a charter",
        lambda app, a: charter.charter_set(app, a.line_id, load_json_file(a.file, "charter")),
    )
    p.add_argument("line_id")
    p.add_argument("file", metavar="charter.json")
    for name, text, handler in (
        ("approve", "Activate a pending or paused charter", charter.charter_approve),
        ("show", "Show a charter and its counters", charter.charter_show),
        ("pause", "Pause an active charter", charter.charter_pause),
    ):
        p = command(g, name, text, lambda app, a, handler=handler: handler(app, a.line_id))
        p.add_argument("line_id")

    p = command(
        top,
        "decide",
        "Apply one decision to a chartered line",
        lambda app, a: charter.decide(app, a.line_id, load_json_file(a.file, "decision")),
        notifier,
    )
    p.add_argument("line_id")
    p.add_argument("file", metavar="decision.json")

    p = command(top, "run", "Drive a chartered line with worker commands", run_line, notifier)
    p.add_argument("line_id")
    for name in ("worker", "writer", "reviewer", "planner"):
        p.add_argument(f"--{name}-cmd", metavar="CMD", help="every role" if name == "worker" else f"only the {name}")
    p.add_argument("--allow-loopback", action="store_true", help="tests only: permit loopback addresses")
    p.add_argument("--max-steps", type=count(1), default=30, metavar="N", help="worker calls (default 30)")
    p.add_argument("--worker-timeout", type=number(0, True), default=30.0, metavar="SEC", help="default 30")

    # metrics
    g = group("tokens", "Record token use")
    p = command(g, "record", "Record one agent call", record_tokens, notifier)
    p.add_argument("--line", required=True)
    p.add_argument("--role", required=True, choices=metrics.ROLES)
    p.add_argument("--task")
    p.add_argument("--tokens-in", type=count(0), default=0, metavar="N")
    p.add_argument("--tokens-out", type=tokens_or_null, metavar="N|null", help="unknown trips the token limit")
    p.add_argument("--tokens-cached", type=count(0), default=0, metavar="N")
    p.add_argument("--duration-ms", type=count(0), default=0, metavar="N")
    p.add_argument("--cost-usd", type=number(0), metavar="F")
    p.add_argument("--adapter", default="")
    p.add_argument("--model", default="")
    p.add_argument("--outcome", default="ok")
    p = command(top, "metrics", "Totals by role and task", lambda app, a: metrics.summarize(app, a.line))
    p.add_argument("--line")
    p = command(top, "status", "One-look overview", lambda app, a: metrics.status(app, a.line))
    p.add_argument("--line")
    return parser


def run_line(app, args):
    flags = {role: getattr(args, f"{role}_cmd") for role in runner.STEPS}
    commands = runner.resolve_commands(flags, args.worker_cmd, os.environ)
    return runner.Runner(
        app, args.line_id, commands, args.allow_loopback, args.max_steps, args.worker_timeout
    ).run()


def record_tokens(app, args):
    fields = ("tokens_in", "tokens_out", "tokens_cached", "duration_ms", "cost_usd", "adapter", "model", "outcome")
    return metrics.record(app, args.line, args.role, args.task, **{name: getattr(args, name) for name in fields})


# -- output ------------------------------------------------------------------------
def render_text(value, indent=""):
    """Plain text for people; scripts should use --json."""
    out = []
    for key, item in value.items():
        if isinstance(item, dict) and item:
            out += [f"{indent}{key}:", *render_text(item, indent + "  ")]
        elif isinstance(item, list) and item and isinstance(item[0], dict):
            out.append(f"{indent}{key}:")
            for row in item:
                lines = render_text(row, indent + "    ")
                out += [f"{indent}  - {lines[0].strip()}", *lines[1:]]
        else:
            if isinstance(item, (list, dict)):
                item = ", ".join(map(str, item)) or "none"
            elif isinstance(item, bool):
                item = "yes" if item else "no"
            out.append(f"{indent}{key}: {'-' if item is None else item}")
    return out


def main(argv=None):
    args = build_parser().parse_args(argv)
    env = os.environ
    app = None
    try:
        app = App(
            getattr(args, "root", None) or env.get("CROSSCHECK_ROOT") or ".crosscheck",
            args.now if "now" in args else env.get("CROSSCHECK_NOW") or None,
            getattr(args, "notify_cmd", None) or env.get("CROSSCHECK_NOTIFY_CMD"),
            getattr(args, "notify_timeout", 5.0),
        )
        if args.command == "init":
            result = app.init(args.max_source_bytes)
        else:
            app.open()
            result = args.handler(app, args)
        if getattr(args, "json", False):
            text = json.dumps(result)
        else:
            text = "\n".join(render_text(result))
    except (Refusal, sqlite3.Error, OSError, ValueError, OverflowError) as exc:
        print(f"crosscheck: {str(exc) or type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if app is not None:
            app.close()
    print(text)
    return 0
