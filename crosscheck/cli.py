"""CrossCheck CLI argument parser and command dispatcher."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Sequence

from crosscheck.charters import approve_charter, pause_charter, set_charter_file, show_charter
from crosscheck.clock import resolve_now
from crosscheck.db import connect, init_workspace, resolve_root
from crosscheck.decisions import decide_file
from crosscheck.errors import CrossCheckError
from crosscheck.fetcher import fetch_source
from crosscheck.lines import close_line, create_line, create_task, list_lines, list_tasks, show_task
from crosscheck.metrics import get_metrics, get_status, record_tokens
from crosscheck.notify import DEFAULT_NOTIFY_TIMEOUT
from crosscheck.reports import submit_report_file
from crosscheck.reviews import approve_checkin, list_checkins, submit_review_file
from crosscheck.runner import DEFAULT_MAX_STEPS, DEFAULT_WORKER_TIMEOUT, run_autonomous
from crosscheck.scheduler import (
    approve_schedule,
    create_schedule,
    list_schedules,
    pause_schedule,
    resume_schedule,
    run_tick,
    update_schedule,
)
from crosscheck.synth import check_synth_due, submit_synth_file


def _parse_nullable_int(val: str) -> int | None:
    if val.strip().lower() == "null":
        return None
    try:
        return int(val)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Expected integer or 'null', got '{val}'.") from exc


def _parse_nullable_float(val: str) -> float | None:
    if val.strip().lower() == "null":
        return None
    try:
        return float(val)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Expected number or 'null', got '{val}'.") from exc


def _make_global_parent() -> argparse.ArgumentParser:
    """Parent parser attached to every subparser so --root/--json/--now work anywhere."""
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--root", dest="root", default=argparse.SUPPRESS, help="Data directory (default: CROSSCHECK_ROOT or ./.crosscheck)")
    p.add_argument("--json", dest="json_out", action="store_true", default=argparse.SUPPRESS, help="Emit a single JSON object to stdout")
    p.add_argument("--now", dest="now", default=argparse.SUPPRESS, help="Override UTC clock (ISO-8601 with timezone)")
    return p


def build_parser() -> argparse.ArgumentParser:
    gparent = _make_global_parent()

    parser = argparse.ArgumentParser(
        prog="crosscheck",
        description="CrossCheck — Self-driving, source-verified research runner.",
    )
    parser.add_argument("--root", dest="root", default=None, help="Data directory (default: CROSSCHECK_ROOT or ./.crosscheck)")
    parser.add_argument("--json", dest="json_out", action="store_true", default=False, help="Emit a single JSON object to stdout")
    parser.add_argument("--now", dest="now", default=None, help="Override UTC clock (ISO-8601 with timezone)")

    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", parents=[gparent], help="Initialize a CrossCheck workspace")
    p_init.add_argument("--max-source-bytes", type=int, default=None, help="Maximum source size in bytes (default: 65536)")
    p_init.set_defaults(handler="init")

    # line
    p_line = sub.add_parser("line", parents=[gparent], help="Manage research lines")
    line_sub = p_line.add_subparsers(dest="subcommand", required=True)

    p_line_create = line_sub.add_parser("create", parents=[gparent], help="Create a new line of questions")
    p_line_create.add_argument("--title", required=True)
    p_line_create.add_argument("--goal", required=True)
    p_line_create.set_defaults(handler="line_create")

    p_line_list = line_sub.add_parser("list", parents=[gparent], help="List all research lines")
    p_line_list.set_defaults(handler="line_list")

    p_line_close = line_sub.add_parser("close", parents=[gparent], help="Close a research line")
    p_line_close.add_argument("line_id")
    p_line_close.set_defaults(handler="line_close")

    # task
    p_task = sub.add_parser("task", parents=[gparent], help="Manage report tasks")
    task_sub = p_task.add_subparsers(dest="subcommand", required=True)

    p_task_create = task_sub.add_parser("create", parents=[gparent], help="Create a new report task")
    p_task_create.add_argument("--line", dest="line_id", required=True)
    p_task_create.add_argument("--question", required=True)
    p_task_create.add_argument("--decision-for", required=True)
    p_task_create.add_argument("--author", default=None)
    p_task_create.set_defaults(handler="task_create")

    p_task_list = task_sub.add_parser("list", parents=[gparent], help="List report tasks")
    p_task_list.add_argument("--line", dest="line_id", default=None)
    p_task_list.set_defaults(handler="task_list")

    p_task_show = task_sub.add_parser("show", parents=[gparent], help="Show task details, sources, and reports")
    p_task_show.add_argument("task_id")
    p_task_show.set_defaults(handler="task_show")

    # fetch
    p_fetch = sub.add_parser("fetch", parents=[gparent], help="Fetch and hash-lock a source URL for a task")
    p_fetch.add_argument("task_id")
    p_fetch.add_argument("url")
    p_fetch.add_argument("--allow-loopback", action="store_true", default=False, help="Allow loopback addresses (test-only)")
    p_fetch.add_argument("--max-bytes", type=int, default=None, help="Override max source bytes for this fetch")
    p_fetch.set_defaults(handler="fetch")

    # report
    p_report = sub.add_parser("report", parents=[gparent], help="Submit and verify research reports")
    report_sub = p_report.add_subparsers(dest="subcommand", required=True)

    p_rep_submit = report_sub.add_parser("submit", parents=[gparent], help="Submit a report JSON for quote verification")
    p_rep_submit.add_argument("task_id")
    p_rep_submit.add_argument("report_json")
    p_rep_submit.add_argument("--author", default=None)
    p_rep_submit.add_argument("--changed", action=argparse.BooleanOptionalAction, default=True)
    p_rep_submit.set_defaults(handler="report_submit")

    # review
    p_review = sub.add_parser("review", parents=[gparent], help="Independent Source-Checker reviews")
    review_sub = p_review.add_subparsers(dest="subcommand", required=True)

    p_rev_submit = review_sub.add_parser("submit", parents=[gparent], help="Submit an independent review for a task")
    p_rev_submit.add_argument("task_id")
    p_rev_submit.add_argument("--reviewer", required=True)
    p_rev_submit.add_argument("review_json")
    p_rev_submit.set_defaults(handler="review_submit")

    # checkin
    p_chk = sub.add_parser("checkin", parents=[gparent], help="Inspect and resolve human check-ins")
    chk_sub = p_chk.add_subparsers(dest="subcommand", required=True)

    p_chk_list = chk_sub.add_parser("list", parents=[gparent], help="List check-ins")
    p_chk_list.add_argument("--line", dest="line_id", default=None)
    p_chk_list.add_argument("--status", default=None)
    p_chk_list.set_defaults(handler="checkin_list")

    p_chk_approve = chk_sub.add_parser("approve", parents=[gparent], help="Resolve an open check-in")
    p_chk_approve.add_argument("checkin_id")
    p_chk_approve.add_argument("--action", required=True, choices=["continue", "approve", "drop"])
    p_chk_approve.add_argument("--note", default=None)
    p_chk_approve.set_defaults(handler="checkin_approve")

    # synth
    p_synth = sub.add_parser("synth", parents=[gparent], help="Epistemic synthesis rollups")
    synth_sub = p_synth.add_subparsers(dest="subcommand", required=True)

    p_synth_due = synth_sub.add_parser("due", parents=[gparent], help="Check whether synthesis is due for a line")
    p_synth_due.add_argument("line_id")
    p_synth_due.add_argument("--threshold", type=int, default=3)
    p_synth_due.set_defaults(handler="synth_due")

    p_synth_submit = synth_sub.add_parser("submit", parents=[gparent], help="Submit an epistemic synthesis")
    p_synth_submit.add_argument("line_id")
    p_synth_submit.add_argument("--author", required=True)
    p_synth_submit.add_argument("synth_json")
    p_synth_submit.set_defaults(handler="synth_submit")

    # schedule
    p_sched = sub.add_parser("schedule", parents=[gparent], help="Manage recurring question schedules")
    sched_sub = p_sched.add_subparsers(dest="subcommand", required=True)

    p_sched_create = sched_sub.add_parser("create", parents=[gparent], help="Create a recurring schedule")
    p_sched_create.add_argument("--line", dest="line_id", required=True)
    p_sched_create.add_argument("--question", required=True)
    p_sched_create.add_argument("--decision-for", required=True)
    p_sched_create.add_argument("--cadence", required=True)
    p_sched_create.add_argument("--at", dest="at_time", required=True)
    p_sched_create.add_argument("--weekday", type=int, default=None)
    p_sched_create.add_argument("--day", dest="day_of_month", type=int, default=None)
    p_sched_create.add_argument("--pause-after", type=int, default=None)
    p_sched_create.set_defaults(handler="schedule_create")

    p_sched_approve = sched_sub.add_parser("approve", parents=[gparent], help="Approve a pending schedule")
    p_sched_approve.add_argument("schedule_id")
    p_sched_approve.set_defaults(handler="schedule_approve")

    p_sched_update = sched_sub.add_parser("update", parents=[gparent], help="Update a schedule (resets approval)")
    p_sched_update.add_argument("schedule_id")
    p_sched_update.add_argument("--question", default=None)
    p_sched_update.add_argument("--cadence", default=None)
    p_sched_update.add_argument("--at", dest="at_time", default=None)
    p_sched_update.add_argument("--weekday", type=int, default=None)
    p_sched_update.add_argument("--day", dest="day_of_month", type=int, default=None)
    p_sched_update.set_defaults(handler="schedule_update")

    p_sched_pause = sched_sub.add_parser("pause", parents=[gparent], help="Pause an active schedule")
    p_sched_pause.add_argument("schedule_id")
    p_sched_pause.add_argument("--reason", default=None)
    p_sched_pause.set_defaults(handler="schedule_pause")

    p_sched_resume = sched_sub.add_parser("resume", parents=[gparent], help="Resume a paused schedule")
    p_sched_resume.add_argument("schedule_id")
    p_sched_resume.set_defaults(handler="schedule_resume")

    p_sched_list = sched_sub.add_parser("list", parents=[gparent], help="List schedules")
    p_sched_list.add_argument("--line", dest="line_id", default=None)
    p_sched_list.set_defaults(handler="schedule_list")

    # tick
    p_tick = sub.add_parser("tick", parents=[gparent], help="Run one atomic scheduler tick")
    p_tick.set_defaults(handler="tick")

    # charter
    p_charter = sub.add_parser("charter", parents=[gparent], help="Manage autonomous line charters")
    charter_sub = p_charter.add_subparsers(dest="subcommand", required=True)

    p_ch_set = charter_sub.add_parser("set", parents=[gparent], help="Set or update a line charter")
    p_ch_set.add_argument("line_id")
    p_ch_set.add_argument("charter_json")
    p_ch_set.set_defaults(handler="charter_set")

    p_ch_approve = charter_sub.add_parser("approve", parents=[gparent], help="Approve a pending or paused charter")
    p_ch_approve.add_argument("line_id")
    p_ch_approve.set_defaults(handler="charter_approve")

    p_ch_show = charter_sub.add_parser("show", parents=[gparent], help="Show a line charter and counters")
    p_ch_show.add_argument("line_id")
    p_ch_show.set_defaults(handler="charter_show")

    p_ch_pause = charter_sub.add_parser("pause", parents=[gparent], help="Pause an active charter")
    p_ch_pause.add_argument("line_id")
    p_ch_pause.set_defaults(handler="charter_pause")

    # decide
    p_decide = sub.add_parser("decide", parents=[gparent], help="Execute a charter-governed decision")
    p_decide.add_argument("line_id")
    p_decide.add_argument("decision_json")
    p_decide.add_argument("--notify-cmd", default=None)
    p_decide.add_argument("--notify-timeout", type=float, default=DEFAULT_NOTIFY_TIMEOUT)
    p_decide.set_defaults(handler="decide")

    # tokens
    p_tokens = sub.add_parser("tokens", parents=[gparent], help="Record token and timing metrics")
    tokens_sub = p_tokens.add_subparsers(dest="subcommand", required=True)

    p_tok_rec = tokens_sub.add_parser("record", parents=[gparent], help="Record a metric row and check token brake")
    p_tok_rec.add_argument("--line", dest="line_id", required=True)
    p_tok_rec.add_argument("--role", required=True)
    p_tok_rec.add_argument("--task", dest="task_id", default=None)
    p_tok_rec.add_argument("--tokens-in", type=int, default=0)
    p_tok_rec.add_argument("--tokens-out", type=_parse_nullable_int, default=None)
    p_tok_rec.add_argument("--tokens-cached", type=int, default=0)
    p_tok_rec.add_argument("--duration-ms", type=int, default=0)
    p_tok_rec.add_argument("--cost-usd", type=_parse_nullable_float, default=None)
    p_tok_rec.add_argument("--adapter", default="")
    p_tok_rec.add_argument("--model", default="")
    p_tok_rec.add_argument("--outcome", default="")
    p_tok_rec.add_argument("--notify-cmd", default=None)
    p_tok_rec.add_argument("--notify-timeout", type=float, default=DEFAULT_NOTIFY_TIMEOUT)
    p_tok_rec.set_defaults(handler="tokens_record")

    # metrics
    p_metrics = sub.add_parser("metrics", parents=[gparent], help="Show token, cost, and duration metrics")
    p_metrics.add_argument("--line", dest="line_id", default=None)
    p_metrics.set_defaults(handler="metrics")

    # status
    p_status = sub.add_parser("status", parents=[gparent], help="Show workspace or line status summary")
    p_status.add_argument("--line", dest="line_id", default=None)
    p_status.set_defaults(handler="status")

    # run
    p_run = sub.add_parser("run", parents=[gparent], help="Run the autonomous multi-harness research loop")
    p_run.add_argument("line_id")
    p_run.add_argument("--worker-cmd", default=None)
    p_run.add_argument("--writer-cmd", default=None)
    p_run.add_argument("--reviewer-cmd", default=None)
    p_run.add_argument("--planner-cmd", default=None)
    p_run.add_argument("--notify-cmd", default=None)
    p_run.add_argument("--allow-loopback", action="store_true", default=False)
    p_run.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    p_run.add_argument("--worker-timeout", type=float, default=DEFAULT_WORKER_TIMEOUT)
    p_run.add_argument("--notify-timeout", type=float, default=DEFAULT_NOTIFY_TIMEOUT)
    p_run.set_defaults(handler="run")

    return parser


def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    now = resolve_now(args.now)
    root = resolve_root(args.root)
    handler = args.handler

    if handler == "init":
        return init_workspace(root, max_source_bytes=args.max_source_bytes)

    if handler == "tick":
        return run_tick(root, now=now)

    conn = connect(root, must_exist=True)
    try:
        if handler == "line_create":
            return create_line(conn, title=args.title, goal=args.goal, now=now)
        if handler == "line_list":
            return list_lines(conn)
        if handler == "line_close":
            return close_line(conn, line_id=args.line_id, now=now)

        if handler == "task_create":
            return create_task(
                conn,
                line_id=args.line_id,
                question=args.question,
                decision_for=args.decision_for,
                author=args.author,
                now=now,
            )
        if handler == "task_list":
            return list_tasks(conn, line_id=args.line_id)
        if handler == "task_show":
            return show_task(conn, task_id=args.task_id)

        if handler == "fetch":
            return fetch_source(
                conn,
                root=root,
                task_id=args.task_id,
                url=args.url,
                now=now,
                allow_loopback=args.allow_loopback,
                max_bytes=args.max_bytes,
            )

        if handler == "report_submit":
            return submit_report_file(
                conn,
                root=root,
                task_id=args.task_id,
                report_json_path=args.report_json,
                now=now,
                author=args.author,
                changed=args.changed,
            )

        if handler == "review_submit":
            return submit_review_file(
                conn,
                task_id=args.task_id,
                reviewer=args.reviewer,
                review_json_path=args.review_json,
                now=now,
            )

        if handler == "checkin_list":
            return list_checkins(conn, line_id=args.line_id, status=args.status)
        if handler == "checkin_approve":
            return approve_checkin(
                conn,
                checkin_id=args.checkin_id,
                action=args.action,
                now=now,
                note=args.note,
            )

        if handler == "synth_due":
            return check_synth_due(conn, line_id=args.line_id, threshold=args.threshold)
        if handler == "synth_submit":
            return submit_synth_file(
                conn,
                line_id=args.line_id,
                author=args.author,
                synth_json_path=args.synth_json,
                now=now,
            )

        if handler == "schedule_create":
            return create_schedule(
                conn,
                line_id=args.line_id,
                question=args.question,
                decision_for=args.decision_for,
                cadence=args.cadence,
                at_time=args.at_time,
                now=now,
                weekday=args.weekday,
                day_of_month=args.day_of_month,
                pause_after=args.pause_after,
            )
        if handler == "schedule_approve":
            return approve_schedule(conn, schedule_id=args.schedule_id, now=now)
        if handler == "schedule_update":
            return update_schedule(
                conn,
                schedule_id=args.schedule_id,
                now=now,
                question=args.question,
                cadence=args.cadence,
                at_time=args.at_time,
                weekday=args.weekday,
                day_of_month=args.day_of_month,
            )
        if handler == "schedule_pause":
            return pause_schedule(conn, schedule_id=args.schedule_id, now=now, reason=args.reason)
        if handler == "schedule_resume":
            return resume_schedule(conn, schedule_id=args.schedule_id, now=now)
        if handler == "schedule_list":
            return list_schedules(conn, line_id=args.line_id)

        if handler == "charter_set":
            return set_charter_file(conn, line_id=args.line_id, charter_json_path=args.charter_json, now=now)
        if handler == "charter_approve":
            return approve_charter(conn, line_id=args.line_id, now=now)
        if handler == "charter_show":
            return show_charter(conn, line_id=args.line_id)
        if handler == "charter_pause":
            return pause_charter(conn, line_id=args.line_id, now=now)

        if handler == "decide":
            return decide_file(
                conn,
                root=root,
                line_id=args.line_id,
                decision_json_path=args.decision_json,
                now=now,
                notify_cmd=args.notify_cmd,
                notify_timeout=args.notify_timeout,
            )

        if handler == "tokens_record":
            res, _notif = record_tokens(
                conn,
                line_id=args.line_id,
                role=args.role,
                now=now,
                task_id=args.task_id,
                tokens_in=args.tokens_in,
                tokens_out=args.tokens_out,
                tokens_cached=args.tokens_cached,
                duration_ms=args.duration_ms,
                cost_usd=args.cost_usd,
                adapter=args.adapter,
                model=args.model,
                outcome=args.outcome,
                notify_cmd=args.notify_cmd,
                notify_timeout=args.notify_timeout,
            )
            return res

        if handler == "metrics":
            return get_metrics(conn, line_id=args.line_id)

        if handler == "status":
            return get_status(conn, line_id=args.line_id)

        if handler == "run":
            return run_autonomous(
                conn,
                root=root,
                line_id=args.line_id,
                now=now,
                worker_cmd=args.worker_cmd,
                writer_cmd=args.writer_cmd,
                reviewer_cmd=args.reviewer_cmd,
                planner_cmd=args.planner_cmd,
                notify_cmd=args.notify_cmd,
                allow_loopback=args.allow_loopback,
                max_steps=args.max_steps,
                worker_timeout=args.worker_timeout,
                notify_timeout=args.notify_timeout,
            )

        raise CrossCheckError(f"Unknown command handler '{handler}'.")
    finally:
        conn.close()


def _format_human(result: dict[str, Any]) -> str:
    return json.dumps(result, indent=2, sort_keys=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = _dispatch(args)
    except CrossCheckError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json_out:
        print(json.dumps(result, sort_keys=True))
    else:
        print(_format_human(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
