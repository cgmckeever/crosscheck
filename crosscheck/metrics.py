"""Append-only token and timing metrics, the token brake, and status views."""

from . import notify
from . import validate as v
from .brakes import trip_tokens
from .lines import active_charter
from .store import new_id
from .validate import Refusal

ROLES = ("writer", "reviewer", "planner", "synthesizer")


def record(store, line_id, role, *, task_id=None, tokens_in=0, tokens_out=None, tokens_cached=0,
           duration_ms=0, cost_usd=None, adapter="", model="", outcome="ok"):
    v.choice(role, ROLES, "--role")
    for name, value in (("tokens_in", tokens_in), ("tokens_cached", tokens_cached),
                        ("duration_ms", duration_ms)):
        v.integer(value, name)
    if tokens_out is not None:
        v.integer(tokens_out, "tokens_out")
    cost_usd = v.cost(cost_usd, "cost_usd")
    with store.tx() as db:
        line = store.line(line_id)
        if task_id is not None and store.task(task_id)["line_id"] != line_id:
            raise Refusal(f"task {task_id} is not part of line {line_id}")
        metric_id = new_id("met")
        db.execute(
            "INSERT INTO metrics (metric_id, line_id, task_id, role, duration_ms, tokens_in,"
            " tokens_out, tokens_cached, cost_usd, adapter, model, outcome, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (metric_id, line_id, task_id, role, duration_ms, tokens_in, tokens_out, tokens_cached,
             cost_usd, adapter, model, outcome, store.stamp()))
        used = line["output_tokens_since_checkin"] + (tokens_out or 0)
        db.execute("UPDATE lines SET output_tokens_since_checkin = ? WHERE line_id = ?",
                   (used, line_id))
        checkin_id = None
        charter = active_charter(store, line_id)
        if charter is not None and line["status"] == "open":
            cap = charter["max_output_tokens"]
            if tokens_out is None:
                checkin_id = trip_tokens(
                    store, line, used, cap,
                    f"A {role} call did not report its output tokens, so the limit of {cap}"
                    " cannot be enforced.")
            elif used >= cap:
                checkin_id = trip_tokens(store, line, used, cap)
        status = store.line(line_id)["status"]
    return {"metric_id": metric_id, "line_id": line_id, "output_tokens_since_checkin": used,
            "limit_tripped": checkin_id is not None, "checkin_id": checkin_id,
            "line_status": status}


_SUMS = ("COALESCE(SUM(duration_ms), 0) AS duration_ms, COALESCE(SUM(tokens_in), 0) AS tokens_in,"
         " COALESCE(SUM(tokens_out), 0) AS tokens_out,"
         " COALESCE(SUM(tokens_cached), 0) AS tokens_cached, SUM(cost_usd) AS cost_usd")


def summary(store, line_id=None):
    if line_id is not None:
        store.line(line_id)
    scope = "(?1 IS NULL OR line_id = ?1)"

    def count(table, condition, column="line_id"):
        return store.one(f"SELECT COUNT(*) AS n FROM {table} WHERE {condition}"
                         f" AND (?1 IS NULL OR {column} = ?1)", line_id)["n"]

    totals = dict(store.one(f"SELECT {_SUMS} FROM metrics WHERE {scope}", line_id))
    by_role = {
        r["role"]: {k: r[k] for k in r.keys() if k != "role"}
        for r in store.all(f"SELECT role, {_SUMS}, COUNT(*) AS count FROM metrics"
                           f" WHERE {scope} GROUP BY role ORDER BY role", line_id)
    }
    by_task = [dict(r) for r in store.all(
        f"SELECT m.task_id, m.line_id, t.duration_ms, t.tokens_in, t.tokens_out, t.tokens_cached,"
        f" t.cost_usd, m.adapter, m.model FROM metrics m JOIN"
        f" (SELECT MAX(seq) AS last, MIN(seq) AS first, {_SUMS} FROM metrics"
        f"  WHERE task_id IS NOT NULL AND {scope} GROUP BY task_id) t ON m.seq = t.last"
        f" ORDER BY t.first", line_id)]
    approved = count("reports", "status = 'approved'")
    totals.update(
        reports_approved=approved,
        reports_returned=count("reports", "status = 'returned'"),
        rounds=count("reports", "round_counted = 1"),
        forks=count("lines", "parent_line_id IS NOT NULL", "parent_line_id"),
        avg_tokens_out_per_report=totals["tokens_out"] / approved if approved else 0.0,
        avg_duration_ms_per_task=(
            sum(t["duration_ms"] for t in by_task) / len(by_task) if by_task else 0.0),
    )
    return {"scope": line_id or "all", "totals": totals, "by_role": by_role, "by_task": by_task}


def status(store, line_id=None):
    if line_id is not None:
        store.line(line_id)
    rows = store.all(
        "SELECT l.line_id, l.title, l.status, c.status AS charter_status,"
        " (SELECT COUNT(*) FROM tasks t WHERE t.line_id = l.line_id AND t.status = 'open')"
        "   AS open_tasks, l.rounds_since_checkin, l.output_tokens_since_checkin"
        " FROM lines l LEFT JOIN charters c USING (line_id)"
        " WHERE ?1 IS NULL OR l.line_id = ?1 ORDER BY l.seq", line_id)

    def count(table, state):
        return store.one(f"SELECT COUNT(*) AS n FROM {table} WHERE status = '{state}'"
                         " AND (?1 IS NULL OR line_id = ?1)", line_id)["n"]
    return {"lines": [dict(r) for r in rows], "open_checkins": count("checkins", "open"),
            "active_schedules": count("schedules", "active")}


def _tokens_out(text):
    return None if text.lower() == "null" else int(text)


def register(cli):
    def handler(store, a):
        notify.configure(store, a.notify_cmd, a.notify_timeout)
        return record(store, a.line, a.role, task_id=a.task, tokens_in=a.tokens_in,
                      tokens_out=a.tokens_out, tokens_cached=a.tokens_cached,
                      duration_ms=a.duration_ms, cost_usd=a.cost_usd, adapter=a.adapter,
                      model=a.model, outcome=a.outcome)

    p = cli.command("tokens record", handler, "record one agent call and apply the token brake")
    p.add_argument("--line", required=True)
    p.add_argument("--role", choices=ROLES, required=True)
    p.add_argument("--task")
    p.add_argument("--tokens-in", type=int, default=0, metavar="N")
    p.add_argument("--tokens-out", type=_tokens_out, metavar="N|null",
                   help="omitted or null trips the brake on a chartered line")
    p.add_argument("--tokens-cached", type=int, default=0, metavar="N")
    p.add_argument("--duration-ms", type=int, default=0, metavar="N")
    p.add_argument("--cost-usd", type=float, metavar="F")
    p.add_argument("--adapter", default="")
    p.add_argument("--model", default="")
    p.add_argument("--outcome", default="ok")
    notify.add_arguments(p)
    p = cli.command("metrics", lambda s, a: summary(s, a.line), "token, time and cost totals")
    p.add_argument("--line")
    p = cli.command("status", lambda s, a: status(s, a.line), "what is running and waiting")
    p.add_argument("--line")
