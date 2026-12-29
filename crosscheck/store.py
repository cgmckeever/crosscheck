"""Data directory, SQLite schema, transactions and clock."""

import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .validate import Refusal

DEFAULT_MAX_SOURCE_BYTES = 65536

# `seq` aliases SQLite's rowid. All "latest", "oldest" and "since" queries order
# by it, never by a wall-clock column.
_SEQ = "seq INTEGER PRIMARY KEY AUTOINCREMENT"

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    f"""CREATE TABLE IF NOT EXISTS lines ({_SEQ},
        line_id TEXT NOT NULL UNIQUE, title TEXT NOT NULL, goal TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open'
            CHECK (status IN ('open','pending_approval','paused','stopped','closed')),
        parent_line_id TEXT REFERENCES lines(line_id),
        parent_report_id TEXT, parent_finding_id TEXT,
        rounds_since_checkin INTEGER NOT NULL DEFAULT 0,
        output_tokens_since_checkin INTEGER NOT NULL DEFAULT 0,
        empty_rounds_streak INTEGER NOT NULL DEFAULT 0,
        token_limit_tripped INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS schedules ({_SEQ},
        schedule_id TEXT NOT NULL UNIQUE, line_id TEXT NOT NULL REFERENCES lines(line_id),
        question TEXT NOT NULL, decision_for TEXT NOT NULL,
        cadence TEXT NOT NULL CHECK (cadence IN ('daily','weekly','monthly')),
        at TEXT NOT NULL, weekday INTEGER NOT NULL DEFAULT 0, day INTEGER NOT NULL DEFAULT 1,
        pause_after INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending_approval','active','paused')),
        pause_reason TEXT, last_run_at TEXT, next_due_at TEXT NOT NULL,
        created_at TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS tasks ({_SEQ},
        task_id TEXT NOT NULL UNIQUE, line_id TEXT NOT NULL REFERENCES lines(line_id),
        question TEXT NOT NULL, decision_for TEXT NOT NULL, author TEXT,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
        schedule_id TEXT REFERENCES schedules(schedule_id),
        late INTEGER NOT NULL DEFAULT 0,
        returns INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS sources ({_SEQ},
        source_id TEXT NOT NULL UNIQUE, task_id TEXT NOT NULL REFERENCES tasks(task_id),
        line_id TEXT NOT NULL REFERENCES lines(line_id),
        url TEXT NOT NULL, final_url TEXT NOT NULL, sha256 TEXT NOT NULL,
        truncated INTEGER NOT NULL, redactions_count INTEGER NOT NULL,
        fetched_at TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS reports ({_SEQ},
        report_id TEXT NOT NULL UNIQUE, task_id TEXT NOT NULL REFERENCES tasks(task_id),
        line_id TEXT NOT NULL REFERENCES lines(line_id), author TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('submitted','approved','returned')),
        changed INTEGER NOT NULL, round_counted INTEGER NOT NULL DEFAULT 0,
        body TEXT NOT NULL, created_at TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS reviews ({_SEQ},
        review_id TEXT NOT NULL UNIQUE, report_id TEXT NOT NULL REFERENCES reports(report_id),
        reviewer TEXT NOT NULL, report_status TEXT NOT NULL,
        needs_escalation INTEGER NOT NULL, single_source_warnings TEXT NOT NULL,
        body TEXT NOT NULL, created_at TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS contradictions ({_SEQ},
        line_id TEXT NOT NULL REFERENCES lines(line_id),
        report_id TEXT NOT NULL REFERENCES reports(report_id),
        contradicted_report_id TEXT NOT NULL REFERENCES reports(report_id),
        UNIQUE (report_id, contradicted_report_id))""",
    f"""CREATE TABLE IF NOT EXISTS checkins ({_SEQ},
        checkin_id TEXT NOT NULL UNIQUE, line_id TEXT NOT NULL REFERENCES lines(line_id),
        task_id TEXT, report_id TEXT, schedule_id TEXT,
        kind TEXT NOT NULL CHECK (kind IN ('decision','info','limit_rounds','limit_tokens',
            'empty_rounds','fork_approval','unanswered_decisions','escalation','worker_failed')),
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved')),
        title TEXT NOT NULL, summary TEXT NOT NULL, action TEXT, note TEXT,
        created_at TEXT NOT NULL, resolved_at TEXT)""",
    f"""CREATE TABLE IF NOT EXISTS syntheses ({_SEQ},
        synth_id TEXT NOT NULL UNIQUE, line_id TEXT NOT NULL REFERENCES lines(line_id),
        author TEXT NOT NULL, body TEXT NOT NULL, independent_sources TEXT NOT NULL,
        last_report_seq INTEGER NOT NULL, last_contradiction_seq INTEGER NOT NULL,
        created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS charters (
        line_id TEXT PRIMARY KEY REFERENCES lines(line_id),
        status TEXT NOT NULL CHECK (status IN ('pending_approval','active','paused')),
        body TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS decisions ({_SEQ},
        decision_id TEXT NOT NULL UNIQUE, line_id TEXT NOT NULL REFERENCES lines(line_id),
        requested TEXT NOT NULL, outcome TEXT NOT NULL, created_at TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS metrics ({_SEQ},
        metric_id TEXT NOT NULL UNIQUE, line_id TEXT NOT NULL REFERENCES lines(line_id),
        task_id TEXT, role TEXT NOT NULL, duration_ms INTEGER NOT NULL,
        tokens_in INTEGER NOT NULL, tokens_out INTEGER, tokens_cached INTEGER NOT NULL,
        cost_usd REAL, adapter TEXT NOT NULL, model TEXT NOT NULL, outcome TEXT NOT NULL,
        created_at TEXT NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS notifications ({_SEQ},
        event TEXT NOT NULL, line_id TEXT, payload TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('sent','failed','timeout')),
        exit_code INTEGER, created_at TEXT NOT NULL)""",
]


def new_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def parse_time(value, what="--now"):
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            raise Refusal(f"{what} must include a timezone (Z or +00:00): {value}")
        return moment.astimezone(timezone.utc).replace(microsecond=0)
    except (ValueError, OverflowError):
        raise Refusal(f"{what} is not a valid ISO 8601 timestamp: {value}") from None


def iso(moment):
    return moment.replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


class Store:
    """One open data directory plus the clock and notifier used by a command."""

    def __init__(self, root, fixed_now=None):
        self.root = Path(root).expanduser().resolve()
        self.db_path = self.root / "crosscheck.db"
        self.fixed_now = fixed_now
        self.db = None
        self.notifier = None
        self._events = []
        self._files = []

    # -- clock -----------------------------------------------------------
    def now(self):
        return self.fixed_now or datetime.now(timezone.utc).replace(microsecond=0)

    def stamp(self):
        return iso(self.now())

    # -- lifecycle -------------------------------------------------------
    def _connect(self, mode):
        self.db = sqlite3.connect(
            f"{self.db_path.as_uri()}?mode={mode}", uri=True, timeout=5, isolation_level=None
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout = 5000")
        self.db.execute("PRAGMA foreign_keys = ON")

    def open(self):
        if not self.db_path.is_file():
            raise Refusal(f"no CrossCheck data at {self.root} (run `crosscheck init` first)")
        self._connect("rw")

    def init(self, max_source_bytes):
        for directory in (self.root, self.root / "sources", self.root / "reports"):
            directory.mkdir(parents=True, exist_ok=True)
        self._connect("rwc")
        self.db.execute("PRAGMA journal_mode = WAL")
        with self.tx() as db:
            for statement in SCHEMA:
                db.execute(statement)
            db.execute(
                "INSERT OR IGNORE INTO meta VALUES ('max_source_bytes', ?)",
                (str(DEFAULT_MAX_SOURCE_BYTES),),
            )
            if max_source_bytes is not None:
                db.execute(
                    "UPDATE meta SET value = ? WHERE key = 'max_source_bytes'",
                    (str(max_source_bytes),),
                )
        return self.max_source_bytes()

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def max_source_bytes(self):
        return int(self.one("SELECT value FROM meta WHERE key = 'max_source_bytes'")["value"])

    # -- transactions ----------------------------------------------------
    @contextmanager
    def tx(self):
        """Atomic unit of work: rows and files both land, or neither does.

        Queued notifications go out only after the commit, so a refusal can
        never notify and a slow notifier can never hold the write lock.
        """
        self.db.execute("BEGIN IMMEDIATE")
        self._events, self._files = [], []
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            for path in self._files:
                path.unlink(missing_ok=True)
            self._events = []
            raise
        events, self._events = self._events, []
        if self.notifier is not None:
            for event in events:
                self.notifier.deliver(self, event)

    def write_file(self, path, data):
        """Write a new file inside tx(); it is removed again on rollback."""
        self._files.append(path)
        path.write_bytes(data)

    def queue_event(self, event):
        self._events.append(event)

    # -- queries ---------------------------------------------------------
    def one(self, sql, *params):
        return self.db.execute(sql, params).fetchone()

    def all(self, sql, *params):
        return self.db.execute(sql, params).fetchall()

    def _get(self, table, key, value):
        row = self.one(f"SELECT * FROM {table} WHERE {key} = ?", value)
        if row is None:
            raise Refusal(f"unknown {key}: {value}")
        return row

    def line(self, line_id):
        return self._get("lines", "line_id", line_id)

    def task(self, task_id):
        return self._get("tasks", "task_id", task_id)

    def schedule(self, schedule_id):
        return self._get("schedules", "schedule_id", schedule_id)

    def checkin(self, checkin_id):
        return self._get("checkins", "checkin_id", checkin_id)

    def open_line(self, line_id):
        line = self.line(line_id)
        if line["status"] != "open":
            raise Refusal(f"line {line_id} is {line['status']}, not open")
        return line

    def source_path(self, source_id):
        return self.root / "sources" / f"{source_id}.txt"

    def report_path(self, report_id):
        return self.root / "reports" / f"{report_id}.md"

    def set_line_status(self, line_id, status):
        self.db.execute("UPDATE lines SET status = ? WHERE line_id = ?", (status, line_id))
