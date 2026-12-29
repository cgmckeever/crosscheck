"""The data directory: SQLite database, saved sources and rendered reports."""

import sqlite3
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from .errors import CrossCheckError

DEFAULT_MAX_SOURCE_BYTES = 65536

# `seq` is an alias of SQLite's rowid: all "latest"/"oldest" queries order by it.
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS lines (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        line_id TEXT NOT NULL UNIQUE,
        title TEXT NOT NULL,
        goal TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN
            ('open', 'pending_approval', 'paused', 'stopped', 'closed')),
        parent_line_id TEXT REFERENCES lines(line_id),
        parent_report_id TEXT,
        parent_finding_id TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS tasks (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL UNIQUE,
        line_id TEXT NOT NULL REFERENCES lines(line_id),
        question TEXT NOT NULL,
        decision_for TEXT NOT NULL,
        author TEXT,
        status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
        scheduled INTEGER NOT NULL DEFAULT 0,
        schedule_id TEXT,
        late INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sources (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id TEXT NOT NULL UNIQUE,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        url TEXT NOT NULL,
        final_url TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        truncated INTEGER NOT NULL,
        redactions_count INTEGER NOT NULL,
        fetched_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reports (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        report_id TEXT NOT NULL UNIQUE,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        author TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('submitted', 'approved', 'returned')),
        changed INTEGER NOT NULL,
        body_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reviews (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        review_id TEXT NOT NULL UNIQUE,
        report_id TEXT NOT NULL REFERENCES reports(report_id),
        reviewer TEXT NOT NULL,
        report_status TEXT NOT NULL CHECK (report_status IN ('approved', 'returned')),
        needs_escalation INTEGER NOT NULL,
        single_source_warnings_json TEXT NOT NULL,
        body_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS checkins (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        checkin_id TEXT NOT NULL UNIQUE,
        line_id TEXT NOT NULL REFERENCES lines(line_id),
        task_id TEXT REFERENCES tasks(task_id),
        report_id TEXT REFERENCES reports(report_id),
        schedule_id TEXT,
        kind TEXT NOT NULL CHECK (kind IN
            ('decision', 'info', 'limit_rounds', 'limit_tokens', 'empty_rounds',
             'fork_approval', 'unanswered_decisions', 'escalation', 'worker_failed')),
        status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
        title TEXT NOT NULL,
        summary TEXT NOT NULL,
        action TEXT,
        note TEXT,
        created_at TEXT NOT NULL,
        resolved_at TEXT
    )""",
    # last_review_seq: the newest review when the synthesis was made. Approvals
    # after it are new material for the next synthesis.
    """CREATE TABLE IF NOT EXISTS syntheses (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        synth_id TEXT NOT NULL UNIQUE,
        line_id TEXT NOT NULL REFERENCES lines(line_id),
        author TEXT NOT NULL,
        body_json TEXT NOT NULL,
        independent_sources_json TEXT NOT NULL,
        overlapping_authors_json TEXT NOT NULL,
        last_review_seq INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS schedules (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        schedule_id TEXT NOT NULL UNIQUE,
        line_id TEXT NOT NULL REFERENCES lines(line_id),
        question TEXT NOT NULL,
        decision_for TEXT NOT NULL,
        cadence TEXT NOT NULL CHECK (cadence IN ('daily', 'weekly', 'monthly')),
        at TEXT NOT NULL,
        weekday INTEGER NOT NULL DEFAULT 0,
        day INTEGER NOT NULL DEFAULT 1,
        pause_after INTEGER NOT NULL DEFAULT 3,
        status TEXT NOT NULL CHECK (status IN ('pending_approval', 'active', 'paused')),
        pause_reason TEXT,
        last_run_at TEXT,
        next_due_at TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS charters (
        line_id TEXT PRIMARY KEY REFERENCES lines(line_id),
        status TEXT NOT NULL CHECK (status IN ('pending_approval', 'active', 'paused')),
        body_json TEXT NOT NULL,
        rounds_since_checkin INTEGER NOT NULL DEFAULT 0,
        output_tokens_since_checkin INTEGER NOT NULL DEFAULT 0,
        empty_rounds_streak INTEGER NOT NULL DEFAULT 0,
        token_limit_tripped INTEGER NOT NULL DEFAULT 0
    )""",
    # Reports whose round was counted by a decision. Each is counted at most once.
    """CREATE TABLE IF NOT EXISTS counted_rounds (
        report_id TEXT PRIMARY KEY REFERENCES reports(report_id),
        line_id TEXT NOT NULL REFERENCES lines(line_id)
    )""",
    # `action` is what took effect; body_json holds what was asked for.
    """CREATE TABLE IF NOT EXISTS decisions (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        decision_id TEXT NOT NULL UNIQUE,
        line_id TEXT NOT NULL REFERENCES lines(line_id),
        action TEXT NOT NULL,
        stop_reason TEXT,
        created_task_id TEXT REFERENCES tasks(task_id),
        forked_line_id TEXT REFERENCES lines(line_id),
        checkin_id TEXT REFERENCES checkins(checkin_id),
        body_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    # tokens_out is NULL when the caller could not report it.
    """CREATE TABLE IF NOT EXISTS metrics (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        metric_id TEXT NOT NULL UNIQUE,
        line_id TEXT NOT NULL REFERENCES lines(line_id),
        task_id TEXT REFERENCES tasks(task_id),
        role TEXT NOT NULL CHECK (role IN ('writer', 'reviewer', 'planner', 'synthesizer')),
        duration_ms INTEGER NOT NULL,
        tokens_in INTEGER NOT NULL,
        tokens_out INTEGER,
        tokens_cached INTEGER NOT NULL,
        cost_usd REAL,
        adapter TEXT NOT NULL,
        model TEXT NOT NULL,
        outcome TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS notifications (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        notification_id TEXT NOT NULL UNIQUE,
        event TEXT NOT NULL,
        line_id TEXT NOT NULL REFERENCES lines(line_id),
        status TEXT NOT NULL CHECK (status IN ('sent', 'failed', 'timeout')),
        exit_code INTEGER,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS tasks_by_line ON tasks(line_id)",
    "CREATE INDEX IF NOT EXISTS tasks_by_schedule ON tasks(schedule_id)",
    "CREATE INDEX IF NOT EXISTS sources_by_task ON sources(task_id)",
    "CREATE INDEX IF NOT EXISTS reports_by_task ON reports(task_id)",
    "CREATE INDEX IF NOT EXISTS reviews_by_report ON reviews(report_id)",
    "CREATE INDEX IF NOT EXISTS checkins_by_line ON checkins(line_id)",
    "CREATE INDEX IF NOT EXISTS metrics_by_line ON metrics(line_id)",
)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class Store:
    def __init__(self, root: Path, conn: sqlite3.Connection):
        self.root = root
        self.conn = conn

    @staticmethod
    def db_path(root: Path) -> Path:
        return root / "crosscheck.db"

    @classmethod
    def initialize(cls, root: Path, max_source_bytes: int | None) -> int:
        """Create or update the data directory; return the stored byte cap."""
        for directory in (root, root / "sources", root / "reports"):
            directory.mkdir(parents=True, exist_ok=True)
        with closing(_connect(cls.db_path(root), create=True)) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            store = cls(root, conn)
            with store.transaction():
                for statement in SCHEMA:
                    conn.execute(statement)
                conn.execute(
                    "INSERT OR IGNORE INTO settings VALUES ('max_source_bytes', ?)",
                    (str(DEFAULT_MAX_SOURCE_BYTES),),
                )
                if max_source_bytes is not None:
                    conn.execute(
                        "UPDATE settings SET value = ? WHERE key = 'max_source_bytes'",
                        (str(max_source_bytes),),
                    )
            return store.max_source_bytes()

    @classmethod
    @contextmanager
    def open(cls, root: Path):
        """Open an existing data directory; never creates anything."""
        path = cls.db_path(root)
        if not path.is_file():
            raise CrossCheckError(f"not initialized: {path} not found (run `crosscheck init`)")
        with closing(_connect(path, create=False)) as conn:
            yield cls(root, conn)

    @contextmanager
    def transaction(self):
        """Hold the write lock for the block; roll back on any exception."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def max_source_bytes(self) -> int:
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key = 'max_source_bytes'"
        ).fetchone()
        return int(row["value"])

    def source_path(self, source_id: str) -> Path:
        return self.root / "sources" / f"{source_id}.txt"

    def report_path(self, report_id: str) -> Path:
        return self.root / "reports" / f"{report_id}.md"

    def brief_path(self, line_id: str) -> Path:
        return self.root / "reports" / f"{line_id}-brief.md"

    def get_line(self, line_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM lines WHERE line_id = ?", (line_id,)).fetchone()
        if row is None:
            raise CrossCheckError(f"unknown line: {line_id}")
        return row

    def get_task(self, task_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise CrossCheckError(f"unknown task: {task_id}")
        return row

    def require_open_line(self, line_id: str) -> sqlite3.Row:
        line = self.get_line(line_id)
        if line["status"] != "open":
            raise CrossCheckError(f"line {line_id} is {line['status']}, not open")
        return line

    def require_open_task(self, task_id: str) -> sqlite3.Row:
        """Return the task if both it and its line accept new work."""
        task = self.get_task(task_id)
        if task["status"] != "open":
            raise CrossCheckError(f"task {task_id} is {task['status']}, not open")
        self.require_open_line(task["line_id"])
        return task


def _connect(path: Path, *, create: bool) -> sqlite3.Connection:
    mode = "rwc" if create else "rw"
    conn = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def new_file(path: Path, data: bytes):
    """Write a new file for the block, deleting it again if the block fails."""
    handle = open(path, "xb")
    try:
        with handle:
            handle.write(data)
        yield
    except BaseException:
        path.unlink(missing_ok=True)
        raise


@contextmanager
def replaced_file(path: Path, data: bytes):
    """Write a file for the block, restoring what was there before if it fails."""
    previous = path.read_bytes() if path.exists() else None
    try:
        path.write_bytes(data)
        yield
    except BaseException:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(previous)
        raise
