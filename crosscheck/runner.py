"""Epic 4.4: Multi-harness 3-step autonomous `crosscheck run` driver."""

from __future__ import annotations

import json
import os
import shlex
import signal
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import require_line
from crosscheck.decisions import execute_decision
from crosscheck.errors import CrossCheckError
from crosscheck.fetcher import fetch_source
from crosscheck.metrics import record_tokens
from crosscheck.notify import DEFAULT_NOTIFY_TIMEOUT, send_notification
from crosscheck.reports import submit_report_data
from crosscheck.reviews import create_checkin, submit_review_data
from crosscheck.scheduler import pause_active_schedules_for_line

DEFAULT_MAX_STEPS = 30
DEFAULT_WORKER_TIMEOUT = 30.0


def _resolve_role_cmd(
    role: str,
    *,
    role_cli: str | None,
    worker_cli: str | None,
) -> str | None:
    env_role = os.environ.get(f"CROSSCHECK_{role.upper()}_CMD")
    env_worker = os.environ.get("CROSSCHECK_WORKER_CMD")
    for candidate in (role_cli, worker_cli, env_role, env_worker):
        if candidate is not None and candidate.strip():
            return candidate.strip()
    return None


def _load_sources_for_task(conn: sqlite3.Connection, task_id: str | None) -> list[dict[str, Any]]:
    if task_id is None:
        return []
    rows = conn.execute(
        "SELECT * FROM sources WHERE task_id = ? ORDER BY seq ASC",
        (task_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        p = Path(r["file_path"])
        text = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
        out.append(
            {
                "source_id": r["source_id"],
                "url": r["url"],
                "final_url": r["final_url"],
                "sha256": r["sha256"],
                "truncated": bool(r["truncated"]),
                "redactions_count": int(r["redactions_count"]),
                "text": text,
            }
        )
    return out


def _report_row_to_stdin(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    return {
        "report_id": r["report_id"],
        "author": r["author"],
        "status": r["status"],
        "changed": bool(r["changed"]),
        "question": r["question"],
        "answer": r["answer"],
        "findings": json.loads(r["findings_json"]),
        "confidence": r["confidence"],
        "confidence_why": r["confidence_why"],
        "not_found": json.loads(r["not_found_json"]),
        "next_task": r["next_task"],
    }


def _review_row_to_stdin(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    return {
        "review_id": r["review_id"],
        "reviewer": r["reviewer"],
        "report_status": r["report_status"],
        "needs_escalation": bool(r["needs_escalation"]),
        "single_source_warnings": json.loads(r["single_source_warnings_json"]),
        "checks": json.loads(r["checks_json"]),
        "counter_search_note": r["counter_search_note"],
        "overall_note": r["overall_note"],
        "contradicts_reports": json.loads(r["contradicts_reports_json"]),
    }


def _task_row_to_stdin(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    return {
        "task_id": r["task_id"],
        "question": r["question"],
        "decision_for": r["decision_for"],
    }


def _invoke_worker(
    cmd_str: str,
    stdin_obj: dict[str, Any],
    timeout_sec: float,
) -> tuple[bool, str | None, dict[str, Any] | None, int, str]:
    """Execute worker subprocess via shlex.split(shell=False, start_new_session=True).

    Returns (ok, error_msg, parsed_json_or_none, duration_ms, outcome_label).
    """
    start = time.monotonic()
    try:
        argv = shlex.split(cmd_str)
        if not argv:
            return False, "Empty worker command", None, 0, "failed"
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=True,
        )
    except OSError as exc:
        dur = max(0, int((time.monotonic() - start) * 1000))
        return False, f"Failed to launch worker '{cmd_str}': {exc}", None, dur, "failed"

    stdin_bytes = json.dumps(stdin_obj).encode("utf-8")
    try:
        stdout_bytes, stderr_bytes = proc.communicate(input=stdin_bytes, timeout=float(timeout_sec))
        dur = max(0, int((time.monotonic() - start) * 1000))
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.communicate(timeout=1.0)
        except Exception:
            pass
        dur = max(0, int((time.monotonic() - start) * 1000))
        return False, f"Worker timed out after {timeout_sec}s", None, dur, "timeout"

    if proc.returncode != 0:
        err_tail = stderr_bytes.decode("utf-8", errors="replace").strip()[:300]
        return (
            False,
            f"Worker exited with code {proc.returncode}" + (f": {err_tail}" if err_tail else ""),
            None,
            dur,
            "failed",
        )

    raw_out = stdout_bytes.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        return False, f"Worker emitted invalid JSON: {exc}", None, dur, "failed"

    if not isinstance(parsed, dict):
        return False, "Worker stdout JSON must be an object", None, dur, "failed"

    if parsed.get("ok") is not True:
        return False, f"Worker returned ok={parsed.get('ok')!r}", parsed, dur, "failed"

    return True, None, parsed, dur, "ok"


def _extract_metrics_fields(parsed: dict[str, Any] | None) -> dict[str, Any]:
    """Extract worker metrics dict; missing metrics or missing tokens_out yields tokens_out=None (fail-closed)."""
    if not isinstance(parsed, dict):
        return {
            "tokens_in": 0,
            "tokens_out": None,
            "tokens_cached": 0,
            "cost_usd": None,
            "adapter": "",
            "model": "",
        }
    m = parsed.get("metrics")
    if not isinstance(m, dict):
        return {
            "tokens_in": 0,
            "tokens_out": None,
            "tokens_cached": 0,
            "cost_usd": None,
            "adapter": "",
            "model": "",
        }

    def _safe_non_neg_int(val: Any, default: int = 0) -> int:
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            return default
        return val

    raw_out = m.get("tokens_out", None)
    if raw_out is None or isinstance(raw_out, bool) or not isinstance(raw_out, int) or raw_out < 0:
        tokens_out: int | None = None
    else:
        tokens_out = raw_out

    raw_cost = m.get("cost_usd", None)
    if raw_cost is None or isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)) or float(raw_cost) < 0:
        cost_usd: float | None = None
    else:
        cost_usd = float(raw_cost)

    adapter = m.get("adapter", "")
    model = m.get("model", "")
    return {
        "tokens_in": _safe_non_neg_int(m.get("tokens_in", 0), 0),
        "tokens_out": tokens_out,
        "tokens_cached": _safe_non_neg_int(m.get("tokens_cached", 0), 0),
        "cost_usd": cost_usd,
        "adapter": adapter if isinstance(adapter, str) else "",
        "model": model if isinstance(model, str) else "",
    }


def run_autonomous(
    conn: sqlite3.Connection,
    *,
    root: Path,
    line_id: str,
    now: datetime,
    worker_cmd: str | None = None,
    writer_cmd: str | None = None,
    reviewer_cmd: str | None = None,
    planner_cmd: str | None = None,
    notify_cmd: str | None = None,
    allow_loopback: bool = False,
    max_steps: int = DEFAULT_MAX_STEPS,
    worker_timeout: float = DEFAULT_WORKER_TIMEOUT,
    notify_timeout: float = DEFAULT_NOTIFY_TIMEOUT,
) -> dict[str, Any]:
    """Run the deterministic resume-safe write -> review -> decide loop."""
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
        raise CrossCheckError("'--max-steps' must be an integer >= 1.")
    if worker_timeout <= 0:
        raise CrossCheckError("'--worker-timeout' must be > 0.")
    if notify_timeout <= 0:
        raise CrossCheckError("'--notify-timeout' must be > 0.")

    line = require_line(conn, line_id)
    if line["status"] != "open":
        raise CrossCheckError(
            f"Cannot run line '{line_id}': line status is '{line['status']}' (must be 'open')."
        )
    charter_row = conn.execute(
        "SELECT * FROM charters WHERE line_id = ?",
        (line_id,),
    ).fetchone()
    if charter_row is None or charter_row["status"] != "active":
        st = charter_row["status"] if charter_row else "none"
        raise CrossCheckError(
            f"Cannot run line '{line_id}': charter status is '{st}' (must be 'active')."
        )

    role_cmds = {
        "writer": _resolve_role_cmd("writer", role_cli=writer_cmd, worker_cli=worker_cmd),
        "reviewer": _resolve_role_cmd("reviewer", role_cli=reviewer_cmd, worker_cli=worker_cmd),
        "planner": _resolve_role_cmd("planner", role_cli=planner_cmd, worker_cli=worker_cmd),
    }

    steps_executed = 0
    rounds_completed = 0
    forked_lines: list[str] = []
    report_path: str | None = None
    notifications_sent = 0

    # Per-run retry / loop-guard state
    returns_per_task: dict[str, int] = {}
    fetch_used_for_task: dict[str, bool] = {}
    fetch_failures_for_task: dict[str, int] = {}
    write_refusals_for_task: dict[str, int] = {}
    review_refusals_for_task: dict[str, int] = {}
    decide_refusals = 0
    pending_retry_error: dict[tuple[str, str], str] = {}

    def trigger_worker_failed(reason: str, task_id: str | None = None) -> dict[str, Any]:
        nonlocal notifications_sent
        ts = format_timestamp(now)
        conn.execute(
            "UPDATE lines SET status = 'paused', updated_at = ? WHERE line_id = ?",
            (ts, line_id),
        )
        pause_active_schedules_for_line(
            conn, line_id=line_id, now=now, reason="line_paused_or_limit"
        )
        chk_id = create_checkin(
            conn,
            line_id=line_id,
            task_id=task_id,
            kind="worker_failed",
            title=f"Worker failed on line '{line_id}'",
            summary=reason,
            now=now,
            commit=False,
        )
        conn.commit()
        if send_notification(
            conn,
            event="checkin_needed",
            now=now,
            line_id=line_id,
            task_id=task_id,
            title=f"Check-in needed: worker failure on {line['title']}",
            summary=reason,
            recommended_action="Inspect worker failure and approve continue.",
            reply_cmd=f"crosscheck checkin approve {chk_id} --action continue",
            notify_cmd=notify_cmd,
            notify_timeout=notify_timeout,
        ):
            notifications_sent += 1

        return {
            "line_id": line_id,
            "line_status": "paused",
            "rounds_completed": rounds_completed,
            "steps_executed": steps_executed,
            "stop_reason": "worker_failed",
            "checkin_id": chk_id,
            "forked_lines": forked_lines,
            "report_path": report_path,
            "notifications_sent": notifications_sent,
        }

    while True:
        cur_line = require_line(conn, line_id)
        if cur_line["status"] != "open":
            return {
                "line_id": line_id,
                "line_status": cur_line["status"],
                "rounds_completed": rounds_completed,
                "steps_executed": steps_executed,
                "stop_reason": "stopped",
                "checkin_id": None,
                "forked_lines": forked_lines,
                "report_path": report_path,
                "notifications_sent": notifications_sent,
            }

        if steps_executed >= max_steps:
            return {
                "line_id": line_id,
                "line_status": "open",
                "rounds_completed": rounds_completed,
                "steps_executed": steps_executed,
                "stop_reason": "max_steps",
                "checkin_id": None,
                "forked_lines": forked_lines,
                "report_path": report_path,
                "notifications_sent": notifications_sent,
            }

        # Refresh charter in case anything changed
        cur_charter_row = conn.execute(
            "SELECT * FROM charters WHERE line_id = ?",
            (line_id,),
        ).fetchone()
        charter_cfg = json.loads(cur_charter_row["charter_json"])
        line_stdin = {
            "line_id": cur_line["line_id"],
            "title": cur_line["title"],
            "goal": cur_line["goal"],
        }

        # Determine next deterministic step (cases 1..4)
        open_tasks = conn.execute(
            "SELECT * FROM tasks WHERE line_id = ? AND status = 'open' ORDER BY seq ASC",
            (line_id,),
        ).fetchall()

        submitted_task: sqlite3.Row | None = None
        submitted_report: sqlite3.Row | None = None
        write_task: sqlite3.Row | None = None
        write_prev_report: sqlite3.Row | None = None
        write_prev_review: sqlite3.Row | None = None

        for t in open_tasks:
            latest_rep = conn.execute(
                "SELECT * FROM reports WHERE task_id = ? ORDER BY seq DESC LIMIT 1",
                (t["task_id"],),
            ).fetchone()
            if latest_rep is not None and latest_rep["status"] == "submitted":
                if submitted_task is None:
                    submitted_task = t
                    submitted_report = latest_rep
            else:
                if write_task is None:
                    write_task = t
                    if latest_rep is not None and latest_rep["status"] == "returned":
                        write_prev_report = latest_rep
                        write_prev_review = conn.execute(
                            "SELECT * FROM reviews WHERE report_id = ? ORDER BY seq DESC LIMIT 1",
                            (latest_rep["report_id"],),
                        ).fetchone()

        if submitted_task is not None:
            role = "reviewer"
            step = "review"
            active_task = submitted_task
            active_task_id: str | None = submitted_task["task_id"]
            retry_key = ("review", submitted_task["task_id"])
            stdin_payload = {
                "role": "reviewer",
                "step": "review",
                "line": line_stdin,
                "charter": charter_cfg,
                "task": _task_row_to_stdin(submitted_task),
                "sources": _load_sources_for_task(conn, submitted_task["task_id"]),
                "report": _report_row_to_stdin(submitted_report),
                "review": None,
                "retry_error": pending_retry_error.get(retry_key),
            }
        elif write_task is not None:
            role = "writer"
            step = "write"
            active_task = write_task
            active_task_id = write_task["task_id"]
            retry_key = ("write", write_task["task_id"])
            stdin_payload = {
                "role": "writer",
                "step": "write",
                "line": line_stdin,
                "charter": charter_cfg,
                "task": _task_row_to_stdin(write_task),
                "sources": _load_sources_for_task(conn, write_task["task_id"]),
                "report": _report_row_to_stdin(write_prev_report),
                "review": _review_row_to_stdin(write_prev_review),
                "retry_error": pending_retry_error.get(retry_key),
            }
        else:
            role = "planner"
            step = "decide"
            retry_key = ("decide", line_id)
            latest_approved = conn.execute(
                "SELECT * FROM reports WHERE line_id = ? AND status = 'approved' ORDER BY seq DESC LIMIT 1",
                (line_id,),
            ).fetchone()
            if latest_approved is not None:
                active_task = conn.execute(
                    "SELECT * FROM tasks WHERE task_id = ?",
                    (latest_approved["task_id"],),
                ).fetchone()
                active_task_id = latest_approved["task_id"]
                latest_rev = conn.execute(
                    "SELECT * FROM reviews WHERE report_id = ? ORDER BY seq DESC LIMIT 1",
                    (latest_approved["report_id"],),
                ).fetchone()
                stdin_payload = {
                    "role": "planner",
                    "step": "decide",
                    "line": line_stdin,
                    "charter": charter_cfg,
                    "task": _task_row_to_stdin(active_task),
                    "sources": _load_sources_for_task(conn, active_task_id),
                    "report": _report_row_to_stdin(latest_approved),
                    "review": _review_row_to_stdin(latest_rev),
                    "retry_error": pending_retry_error.get(retry_key),
                }
            else:
                active_task = None
                active_task_id = None
                stdin_payload = {
                    "role": "planner",
                    "step": "decide",
                    "line": line_stdin,
                    "charter": charter_cfg,
                    "task": None,
                    "sources": [],
                    "report": None,
                    "review": None,
                    "retry_error": pending_retry_error.get(retry_key),
                }

        cmd = role_cmds[role]
        if not cmd:
            raise CrossCheckError(
                f"No worker command resolved for needed role '{role}' "
                f"(pass --{role}-cmd, --worker-cmd, or set CROSSCHECK_{role.upper()}_CMD / CROSSCHECK_WORKER_CMD)."
            )

        steps_executed += 1
        ok, err_msg, parsed, duration_ms, outcome_label = _invoke_worker(
            cmd, stdin_payload, worker_timeout
        )

        m_fields = _extract_metrics_fields(parsed)

        if not ok:
            # Record metrics without triggering limit_tokens over worker_failed.
            record_tokens(
                conn,
                line_id=line_id,
                role=role,
                now=now,
                task_id=active_task_id,
                tokens_in=m_fields["tokens_in"],
                tokens_out=m_fields["tokens_out"],
                tokens_cached=m_fields["tokens_cached"],
                duration_ms=duration_ms,
                cost_usd=m_fields["cost_usd"],
                adapter=m_fields["adapter"],
                model=m_fields["model"],
                outcome=outcome_label,
                enforce_brake=False,
            )
            return trigger_worker_failed(err_msg or f"{role} worker failed", task_id=active_task_id)

        assert parsed is not None
        # Record metrics via tokens record (fail-closed if tokens_out is None or cap reached).
        tr_res, tr_notif = record_tokens(
            conn,
            line_id=line_id,
            role=role,
            now=now,
            task_id=active_task_id,
            tokens_in=m_fields["tokens_in"],
            tokens_out=m_fields["tokens_out"],
            tokens_cached=m_fields["tokens_cached"],
            duration_ms=duration_ms,
            cost_usd=m_fields["cost_usd"],
            adapter=m_fields["adapter"],
            model=m_fields["model"],
            outcome="ok",
            notify_cmd=notify_cmd,
            notify_timeout=notify_timeout,
            enforce_brake=True,
        )
        if tr_notif:
            notifications_sent += 1
        if tr_res["limit_tripped"]:
            return {
                "line_id": line_id,
                "line_status": tr_res["line_status"],
                "rounds_completed": rounds_completed,
                "steps_executed": steps_executed,
                "stop_reason": "limit_tokens",
                "checkin_id": tr_res["checkin_id"],
                "forked_lines": forked_lines,
                "report_path": report_path,
                "notifications_sent": notifications_sent,
            }

        # Apply step payload
        if step == "write":
            assert active_task_id is not None
            fetch_urls = parsed.get("fetch_urls")
            has_fetch = fetch_urls is not None and isinstance(fetch_urls, list) and len(fetch_urls) > 0
            has_payload = "payload" in parsed and parsed["payload"] is not None

            if has_fetch and has_payload:
                return trigger_worker_failed(
                    "Writer stdout must not include both 'fetch_urls' and 'payload'.",
                    task_id=active_task_id,
                )

            if has_fetch:
                if fetch_used_for_task.get(active_task_id, False):
                    return trigger_worker_failed(
                        "Writer requested 'fetch_urls' more than once in the same write/revision.",
                        task_id=active_task_id,
                    )
                if not all(isinstance(u, str) and u.strip() for u in fetch_urls):
                    return trigger_worker_failed(
                        "Writer 'fetch_urls' must be a list of non-empty URL strings.",
                        task_id=active_task_id,
                    )
                fetch_err: str | None = None
                for u in fetch_urls:
                    try:
                        fetch_source(
                            conn,
                            root=root,
                            task_id=active_task_id,
                            url=u,
                            now=now,
                            allow_loopback=allow_loopback,
                        )
                    except CrossCheckError as exc:
                        fetch_err = str(exc)
                        break

                if fetch_err is not None:
                    fetch_failures_for_task[active_task_id] = fetch_failures_for_task.get(active_task_id, 0) + 1
                    if fetch_failures_for_task[active_task_id] >= 2:
                        return trigger_worker_failed(
                            f"Writer fetch failed twice: {fetch_err}",
                            task_id=active_task_id,
                        )
                    pending_retry_error[retry_key] = fetch_err
                    continue

                fetch_used_for_task[active_task_id] = True
                pending_retry_error.pop(retry_key, None)
                continue

            if not has_payload:
                return trigger_worker_failed(
                    "Writer stdout missing 'payload' (and no non-empty 'fetch_urls').",
                    task_id=active_task_id,
                )

            changed_val = parsed.get("changed", True)
            if not isinstance(changed_val, bool):
                return trigger_worker_failed(
                    "Writer 'changed' field must be a boolean.",
                    task_id=active_task_id,
                )
            try:
                submit_report_data(
                    conn,
                    root=root,
                    task_id=active_task_id,
                    payload=parsed["payload"],
                    now=now,
                    author="run:writer",
                    changed=changed_val,
                )
            except CrossCheckError as exc:
                write_refusals_for_task[active_task_id] = write_refusals_for_task.get(active_task_id, 0) + 1
                if write_refusals_for_task[active_task_id] >= 2:
                    return trigger_worker_failed(
                        f"Writer report submission refused twice: {exc}",
                        task_id=active_task_id,
                    )
                pending_retry_error[retry_key] = str(exc)
                continue

            pending_retry_error.pop(retry_key, None)
            write_refusals_for_task[active_task_id] = 0
            fetch_used_for_task[active_task_id] = False
            fetch_failures_for_task[active_task_id] = 0

        elif step == "review":
            assert active_task_id is not None
            if "payload" not in parsed or parsed["payload"] is None:
                return trigger_worker_failed(
                    "Reviewer stdout missing 'payload'.",
                    task_id=active_task_id,
                )
            try:
                rev_res = submit_review_data(
                    conn,
                    task_id=active_task_id,
                    reviewer="run:reviewer",
                    payload=parsed["payload"],
                    now=now,
                    notify_cmd=notify_cmd,
                    notify_timeout=notify_timeout,
                )
            except CrossCheckError as exc:
                review_refusals_for_task[active_task_id] = review_refusals_for_task.get(active_task_id, 0) + 1
                if review_refusals_for_task[active_task_id] >= 2:
                    return trigger_worker_failed(
                        f"Reviewer submission refused twice: {exc}",
                        task_id=active_task_id,
                    )
                pending_retry_error[retry_key] = str(exc)
                continue

            pending_retry_error.pop(retry_key, None)
            review_refusals_for_task[active_task_id] = 0
            if rev_res["report_status"] == "returned":
                returns_per_task[active_task_id] = returns_per_task.get(active_task_id, 0) + 1
                if returns_per_task[active_task_id] >= 2:
                    return trigger_worker_failed(
                        f"Task '{active_task_id}' report was returned twice by reviewer.",
                        task_id=active_task_id,
                    )
                # Fresh write/revision allowance
                fetch_used_for_task[active_task_id] = False
                fetch_failures_for_task[active_task_id] = 0
                write_refusals_for_task[active_task_id] = 0

        elif step == "decide":
            if "payload" not in parsed or parsed["payload"] is None:
                return trigger_worker_failed(
                    "Planner stdout missing 'payload'.",
                    task_id=active_task_id,
                )
            try:
                dec_res, dec_meta = execute_decision(
                    conn,
                    root=root,
                    line_id=line_id,
                    payload=parsed["payload"],
                    now=now,
                    notify_cmd=notify_cmd,
                    notify_timeout=notify_timeout,
                )
            except CrossCheckError as exc:
                decide_refusals += 1
                if decide_refusals >= 2:
                    return trigger_worker_failed(
                        f"Planner decision refused twice: {exc}",
                        task_id=active_task_id,
                    )
                pending_retry_error[retry_key] = str(exc)
                continue

            pending_retry_error.pop(retry_key, None)
            decide_refusals = 0
            notifications_sent += int(dec_meta["notifications_sent"])
            if dec_meta["is_new_round"]:
                rounds_completed += 1
            if dec_res["forked_line_id"]:
                forked_lines.append(dec_res["forked_line_id"])
            if dec_res["report_path"]:
                report_path = dec_res["report_path"]

            if dec_res["stop_reason"] is not None:
                return {
                    "line_id": line_id,
                    "line_status": dec_res["line_status"],
                    "rounds_completed": rounds_completed,
                    "steps_executed": steps_executed,
                    "stop_reason": dec_res["stop_reason"],
                    "checkin_id": dec_res["checkin_id"],
                    "forked_lines": forked_lines,
                    "report_path": report_path,
                    "notifications_sent": notifications_sent,
                }
