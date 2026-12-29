"""SQLite database management, schema definition, and core helpers."""

from __future__ import annotations

import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from crosscheck.errors import CrossCheckError

DEFAULT_MAX_SOURCE_BYTES = 65536

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lines (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    status TEXT NOT NULL,
    parent_line_id TEXT,
    parent_report_id TEXT,
    parent_finding_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedules (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id TEXT UNIQUE NOT NULL,
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    question TEXT NOT NULL,
    decision_for TEXT NOT NULL,
    cadence TEXT NOT NULL,
    at_time TEXT NOT NULL,
    weekday INTEGER,
    day_of_month INTEGER,
    pause_after INTEGER NOT NULL DEFAULT 3,
    status TEXT NOT NULL,
    pause_reason TEXT,
    last_run_at TEXT,
    next_due_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT UNIQUE NOT NULL,
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    question TEXT NOT NULL,
    decision_for TEXT NOT NULL,
    author TEXT,
    status TEXT NOT NULL,
    scheduled INTEGER NOT NULL DEFAULT 0,
    schedule_id TEXT REFERENCES schedules(schedule_id),
    late INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS sources (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT UNIQUE NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    url TEXT NOT NULL,
    final_url TEXT NOT NULL,
    file_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    truncated INTEGER NOT NULL DEFAULT 0,
    redactions_count INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reports (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id TEXT UNIQUE NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    author TEXT NOT NULL,
    status TEXT NOT NULL,
    changed INTEGER NOT NULL DEFAULT 1,
    report_path TEXT NOT NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    findings_json TEXT NOT NULL,
    confidence TEXT NOT NULL,
    confidence_why TEXT NOT NULL,
    not_found_json TEXT NOT NULL,
    next_task TEXT NOT NULL,
    round_counted INTEGER NOT NULL DEFAULT 0,
    approved_review_seq INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reviews (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id TEXT UNIQUE NOT NULL,
    report_id TEXT NOT NULL REFERENCES reports(report_id),
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    reviewer TEXT NOT NULL,
    report_status TEXT NOT NULL,
    needs_escalation INTEGER NOT NULL DEFAULT 0,
    single_source_warnings_json TEXT NOT NULL,
    checks_json TEXT NOT NULL,
    counter_search_note TEXT NOT NULL,
    overall_note TEXT NOT NULL,
    contradicts_reports_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS report_contradictions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    report_id TEXT NOT NULL REFERENCES reports(report_id),
    contradicted_report_id TEXT NOT NULL REFERENCES reports(report_id),
    review_id TEXT NOT NULL REFERENCES reviews(review_id),
    created_at TEXT NOT NULL,
    UNIQUE(report_id, contradicted_report_id)
);

CREATE TABLE IF NOT EXISTS checkins (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    checkin_id TEXT UNIQUE NOT NULL,
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    task_id TEXT,
    report_id TEXT,
    schedule_id TEXT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    action TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS syntheses (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    synth_id TEXT UNIQUE NOT NULL,
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    author TEXT NOT NULL,
    agreements_json TEXT NOT NULL,
    contradictions_json TEXT NOT NULL,
    unknowns_json TEXT NOT NULL,
    next_task TEXT NOT NULL,
    independent_sources_json TEXT NOT NULL,
    independent_author INTEGER NOT NULL,
    overlapping_authors_json TEXT NOT NULL,
    last_review_seq INTEGER NOT NULL DEFAULT 0,
    last_contradiction_seq INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS charters (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id TEXT UNIQUE NOT NULL REFERENCES lines(line_id),
    status TEXT NOT NULL,
    charter_json TEXT NOT NULL,
    rounds_since_checkin INTEGER NOT NULL DEFAULT 0,
    output_tokens_since_checkin INTEGER NOT NULL DEFAULT 0,
    empty_rounds_streak INTEGER NOT NULL DEFAULT 0,
    token_limit_tripped INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id TEXT UNIQUE NOT NULL,
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    action TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    source_report_id TEXT,
    rationale TEXT NOT NULL,
    found_new INTEGER NOT NULL DEFAULT 1,
    payload_json TEXT NOT NULL,
    stop_reason TEXT,
    created_task_id TEXT,
    forked_line_id TEXT,
    report_path TEXT,
    checkin_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS metrics (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    metric_id TEXT UNIQUE NOT NULL,
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    task_id TEXT,
    role TEXT NOT NULL,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER,
    tokens_cached INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    adapter TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    notification_id TEXT UNIQUE NOT NULL,
    event TEXT NOT NULL,
    line_id TEXT,
    task_id TEXT,
    report_id TEXT,
    parent_line_id TEXT,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    exit_code INTEGER,
    created_at TEXT NOT NULL
);
"""


def new_id(prefix: str) -> str:
    """Generate a collision-free opaque ID with a readable prefix."""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def resolve_root(cli_root: str | None = None) -> Path:
    """Resolve root data directory: --root > CROSSCHECK_ROOT > ./.crosscheck."""
    raw = cli_root if cli_root is not None else os.environ.get("CROSSCHECK_ROOT")
    if raw is None or not raw.strip():
        raw = "./.crosscheck"
    return Path(raw).expanduser().resolve()


def db_path_for(root: Path) -> Path:
    return (root / "crosscheck.db").resolve()


def sources_dir_for(root: Path) -> Path:
    return (root / "sources").resolve()


def reports_dir_for(root: Path) -> Path:
    return (root / "reports").resolve()


def connect(root: Path, *, must_exist: bool = True, isolation_level: str | None = "") -> sqlite3.Connection:
    """Open SQLite connection with WAL mode, busy_timeout=5000, and foreign_keys=ON."""
    db_file = db_path_for(root)
    if must_exist and not db_file.is_file():
        raise CrossCheckError(
            f"Database not found at '{db_file}'. Run 'crosscheck init' first."
        )
    conn = sqlite3.connect(str(db_file), timeout=5.0, isolation_level=isolation_level)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_workspace(root: Path, max_source_bytes: int | None = None) -> dict[str, Any]:
    """Idempotently initialize <root>, crosscheck.db, sources/, and reports/."""
    if max_source_bytes is not None:
        if isinstance(max_source_bytes, bool) or not isinstance(max_source_bytes, int) or max_source_bytes < 1:
            raise CrossCheckError("--max-source-bytes must be an integer >= 1.")

    root.mkdir(parents=True, exist_ok=True)
    sources_dir_for(root).mkdir(parents=True, exist_ok=True)
    reports_dir_for(root).mkdir(parents=True, exist_ok=True)

    conn = connect(root, must_exist=False)
    try:
        conn.executescript(SCHEMA_SQL)
        row = conn.execute("SELECT value FROM config WHERE key = 'max_source_bytes'").fetchone()
        if max_source_bytes is not None:
            stored = max_source_bytes
            conn.execute(
                "INSERT INTO config (key, value) VALUES ('max_source_bytes', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(stored),),
            )
        elif row is None:
            stored = DEFAULT_MAX_SOURCE_BYTES
            conn.execute(
                "INSERT INTO config (key, value) VALUES ('max_source_bytes', ?)",
                (str(stored),),
            )
        else:
            stored = int(row["value"])
        conn.commit()
    finally:
        conn.close()

    return {
        "root": str(root.resolve()),
        "db_path": str(db_path_for(root)),
        "max_source_bytes": stored,
    }


def get_max_source_bytes(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM config WHERE key = 'max_source_bytes'").fetchone()
    if row is None:
        return DEFAULT_MAX_SOURCE_BYTES
    return int(row["value"])


def require_line(conn: sqlite3.Connection, line_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM lines WHERE line_id = ?", (line_id,)).fetchone()
    if row is None:
        raise CrossCheckError(f"Unknown line_id: '{line_id}'.")
    return row


def require_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise CrossCheckError(f"Unknown task_id: '{task_id}'.")
    return row
