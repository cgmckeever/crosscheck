"""SQLite store and the App context every command runs in."""

import contextlib
import datetime as dt
import json
import os
import sqlite3
from pathlib import Path

from .util import Refusal, iso, parse_time

DEFAULT_MAX_SOURCE_BYTES = 65536

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS lines (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, line_id TEXT UNIQUE NOT NULL,
  title TEXT NOT NULL, goal TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('open','pending_approval','paused','stopped','closed')),
  parent_line_id TEXT REFERENCES lines(line_id), parent_report_id TEXT, parent_finding_id TEXT,
  rounds_since_checkin INTEGER NOT NULL DEFAULT 0,
  output_tokens_since_checkin INTEGER NOT NULL DEFAULT 0,
  empty_rounds_streak INTEGER NOT NULL DEFAULT 0,
  token_limit_tripped INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS schedules (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, schedule_id TEXT UNIQUE NOT NULL,
  line_id TEXT NOT NULL REFERENCES lines(line_id),
  question TEXT NOT NULL, decision_for TEXT NOT NULL,
  cadence TEXT NOT NULL CHECK (cadence IN ('daily','weekly','monthly')),
  at TEXT NOT NULL, weekday INTEGER, day INTEGER, pause_after INTEGER NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending_approval','active','paused')),
  pause_reason TEXT, last_run_at TEXT, next_due_at TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT UNIQUE NOT NULL,
  line_id TEXT NOT NULL REFERENCES lines(line_id),
  question TEXT NOT NULL, decision_for TEXT NOT NULL, author TEXT,
  status TEXT NOT NULL CHECK (status IN ('open','closed')),
  schedule_id TEXT REFERENCES schedules(schedule_id), late INTEGER NOT NULL DEFAULT 0,
  returns_since_checkin INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS tasks_by_line ON tasks(line_id);
CREATE TABLE IF NOT EXISTS sources (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT UNIQUE NOT NULL,
  task_id TEXT NOT NULL REFERENCES tasks(task_id),
  url TEXT NOT NULL, final_url TEXT NOT NULL, sha256 TEXT NOT NULL,
  truncated INTEGER NOT NULL, redactions_count INTEGER NOT NULL, fetched_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS sources_by_task ON sources(task_id);
CREATE TABLE IF NOT EXISTS reports (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, report_id TEXT UNIQUE NOT NULL,
  task_id TEXT NOT NULL REFERENCES tasks(task_id), line_id TEXT NOT NULL REFERENCES lines(line_id),
  author TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('submitted','approved','returned')),
  changed INTEGER NOT NULL, round_counted INTEGER NOT NULL DEFAULT 0,
  content TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS reports_by_line ON reports(line_id);
CREATE INDEX IF NOT EXISTS reports_by_task ON reports(task_id);
CREATE TABLE IF NOT EXISTS reviews (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, review_id TEXT UNIQUE NOT NULL,
  report_id TEXT NOT NULL REFERENCES reports(report_id), line_id TEXT NOT NULL,
  reviewer TEXT NOT NULL, report_status TEXT NOT NULL, needs_escalation INTEGER NOT NULL,
  single_source_warnings TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS reviews_by_report ON reviews(report_id);
CREATE TABLE IF NOT EXISTS contradictions (
  review_seq INTEGER NOT NULL REFERENCES reviews(seq), line_id TEXT NOT NULL,
  report_id TEXT NOT NULL, contradicted_report_id TEXT NOT NULL,
  UNIQUE (report_id, contradicted_report_id));
CREATE TABLE IF NOT EXISTS checkins (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, checkin_id TEXT UNIQUE NOT NULL,
  line_id TEXT NOT NULL REFERENCES lines(line_id), task_id TEXT, report_id TEXT, schedule_id TEXT,
  kind TEXT NOT NULL CHECK (kind IN ('decision','info','limit_rounds','limit_tokens','empty_rounds',
    'fork_approval','unanswered_decisions','escalation','worker_failed')),
  status TEXT NOT NULL CHECK (status IN ('open','resolved')),
  title TEXT NOT NULL, summary TEXT NOT NULL, action TEXT, note TEXT,
  created_at TEXT NOT NULL, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS syntheses (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, synth_id TEXT UNIQUE NOT NULL,
  line_id TEXT NOT NULL REFERENCES lines(line_id), author TEXT NOT NULL,
  content TEXT NOT NULL, result TEXT NOT NULL,
  after_review_seq INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS charters (
  line_id TEXT PRIMARY KEY REFERENCES lines(line_id),
  status TEXT NOT NULL CHECK (status IN ('pending_approval','active','paused')),
  content TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS decisions (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, decision_id TEXT UNIQUE NOT NULL,
  line_id TEXT NOT NULL REFERENCES lines(line_id), source_report_id TEXT,
  requested TEXT NOT NULL, result TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS metrics (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, metric_id TEXT UNIQUE NOT NULL,
  line_id TEXT NOT NULL REFERENCES lines(line_id), task_id TEXT, role TEXT NOT NULL,
  duration_ms INTEGER NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER,
  tokens_cached INTEGER NOT NULL, cost_usd REAL, adapter TEXT NOT NULL, model TEXT NOT NULL,
  outcome TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notifications (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL, line_id TEXT, payload TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('sent','failed','timeout')),
  exit_code INTEGER, error TEXT, created_at TEXT NOT NULL);
"""


class App:
    """One command invocation: data directory, clock, connection and pending notifications."""

    def __init__(self, root, now=None, notify_cmd=None, notify_timeout=5.0):
        self.root = Path(root).expanduser().resolve()
        self.db_path = self.root / "crosscheck.db"
        self._now = parse_time(now) if now is not None else None
        self.notify_cmd = notify_cmd
        self.notify_timeout = notify_timeout
        self.notifications_sent = 0
        self.conn = None
        self._events = None
        self._undo = None

    # -- clock -----------------------------------------------------------------
    def now(self):
        return self._now or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    def stamp(self):
        return iso(self.now())

    # -- paths -----------------------------------------------------------------
    def source_path(self, source_id):
        return self.root / "sources" / f"{source_id}.txt"

    def report_path(self, name, suffix=".md"):
        return self.root / "reports" / f"{name}{suffix}"

    # -- connection ------------------------------------------------------------
    def init(self, max_source_bytes=None):
        for folder in (self.root, self.root / "sources", self.root / "reports"):
            folder.mkdir(parents=True, exist_ok=True)
        self._connect("rwc")
        self.conn.execute("PRAGMA journal_mode = WAL")
        with self.tx():
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    self.conn.execute(statement)
            self.conn.execute(
                "INSERT OR IGNORE INTO settings VALUES ('max_source_bytes', ?)", (DEFAULT_MAX_SOURCE_BYTES,)
            )
            if max_source_bytes is not None:
                self.conn.execute(
                    "UPDATE settings SET value = ? WHERE key = 'max_source_bytes'", (max_source_bytes,)
                )
        return {
            "root": str(self.root),
            "db_path": str(self.db_path),
            "max_source_bytes": self.max_source_bytes(),
        }

    def open(self):
        if not self.db_path.is_file():
            raise Refusal(f"no crosscheck.db in {self.root}: run 'crosscheck init' first")
        self._connect("rw")

    def _connect(self, mode):
        self.conn = sqlite3.connect(f"{self.db_path.as_uri()}?mode={mode}", uri=True, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.execute("PRAGMA foreign_keys = ON")

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    # -- transactions ----------------------------------------------------------
    @contextlib.contextmanager
    def tx(self):
        """BEGIN IMMEDIATE; on any error roll back the DB and every file written.

        Notifications queued inside are delivered only after the commit.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        self._events, self._undo = [], []
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            for path, previous in reversed(self._undo):
                if previous is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(previous)
            self._events = self._undo = None
            raise
        events, self._events, self._undo = self._events, None, None
        if events and self.notify_cmd:
            from .notify import deliver  # imported late: notify builds on this module

            for event in events:
                deliver(self, event)

    def write_file(self, path, data):
        """Write a file as part of the current transaction."""
        self._undo.append((path, path.read_bytes() if path.exists() else None))
        partial = path.with_name(path.name + ".partial")
        try:
            partial.write_bytes(data)
            os.replace(partial, path)
        finally:
            partial.unlink(missing_ok=True)

    def queue_event(self, event):
        self._events.append(event)

    # -- queries ---------------------------------------------------------------
    def one(self, sql, *args):
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.conn.execute(sql, args).fetchall()

    def value(self, sql, *args):
        row = self.one(sql, *args)
        return row[0] if row else None

    def insert(self, table, **columns):
        names = ", ".join(columns)
        marks = ", ".join("?" * len(columns))
        cursor = self.conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(columns.values()))
        return cursor.lastrowid

    def max_source_bytes(self):
        return self.value("SELECT value FROM settings WHERE key = 'max_source_bytes'")

    def _get(self, table, column, value, label):
        row = self.one(f"SELECT * FROM {table} WHERE {column} = ?", value)
        if row is None:
            raise Refusal(f"unknown {label} {value!r}")
        return row

    def line(self, line_id):
        return self._get("lines", "line_id", line_id, "line")

    def open_line(self, line_id):
        row = self.line(line_id)
        if row["status"] != "open":
            raise Refusal(f"line {line_id} is {row['status']}, not open")
        return row

    def task(self, task_id):
        return self._get("tasks", "task_id", task_id, "task")

    def schedule(self, schedule_id):
        return self._get("schedules", "schedule_id", schedule_id, "schedule")

    def active_charter(self, line_id):
        """The parsed charter when it is active, else None."""
        content = self.value("SELECT content FROM charters WHERE line_id = ? AND status = 'active'", line_id)
        return json.loads(content) if content else None

    def open_task_count(self, line_id):
        return self.value("SELECT COUNT(*) FROM tasks WHERE line_id = ? AND status = 'open'", line_id)
