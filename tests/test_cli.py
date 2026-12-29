import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

from _support import CliTestCase
from crosscheck.clock import format_utc

REPO = Path(__file__).resolve().parent.parent


class InitTests(CliTestCase):
    def test_every_other_command_refuses_before_init_and_creates_nothing(self):
        for args in (
            ["line", "list"], ["line", "create", "--title", "T", "--goal", "G"],
            ["line", "close", "x"], ["task", "list"], ["task", "show", "x"],
            ["task", "create", "--line", "x", "--question", "Q", "--decision-for", "D"],
            ["fetch", "x", "http://10.0.0.1/"], ["report", "submit", "x", "none.json"],
            ["review", "submit", "x", "none.json", "--reviewer", "bob"], ["checkin", "list"],
            ["checkin", "approve", "x", "--action", "drop"], ["synth", "due", "x"],
            ["synth", "submit", "x", "none.json", "--author", "eve"],
            ["schedule", "create", "--line", "x", "--question", "Q", "--decision-for", "D",
             "--cadence", "daily", "--at", "09:00"],
            ["schedule", "approve", "x"], ["schedule", "update", "x", "--at", "09:00"],
            ["schedule", "pause", "x"], ["schedule", "resume", "x"], ["schedule", "list"],
            ["tick"], ["charter", "set", "x", "none.json"], ["charter", "approve", "x"],
            ["charter", "show", "x"], ["charter", "pause", "x"], ["decide", "x", "none.json"],
            ["tokens", "record", "--line", "x", "--role", "writer"], ["metrics"], ["status"],
            ["run", "x", "--worker-cmd", "true"],
        ):
            with self.subTest(args=args):
                self.refused(*args)
                self.assertFalse(self.root.exists())

    def test_init_is_idempotent_and_keeps_or_updates_the_cap(self):
        first = self.ok("init")
        self.assertEqual(first, {
            "root": str(self.root), "db_path": str(self.root / "crosscheck.db"),
            "max_source_bytes": 65536,
        })
        self.assertTrue((self.root / "sources").is_dir())
        self.assertTrue((self.root / "reports").is_dir())
        self.ok("line", "create", "--title", "T", "--goal", "G")
        self.assertEqual(self.ok("init", "--max-source-bytes", "200")["max_source_bytes"], 200)
        self.assertEqual(self.ok("init")["max_source_bytes"], 200)
        self.assertEqual(len(self.ok("line", "list")["lines"]), 1)

    def test_bad_init_arguments_create_nothing(self):
        for value in ("0", "-1", "abc", "99999999999999999999"):
            self.refused("init", f"--max-source-bytes={value}", code=2)
        self.refused("init", "--now", "2026-01-01T00:00:00")
        self.assertFalse(self.root.exists())

    def test_database_uses_wal(self):
        from crosscheck.store import Store

        self.ok("init")
        with Store.open(self.root) as store:
            self.assertEqual(store.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(store.conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)


class GlobalFlagTests(CliTestCase):
    def test_flags_work_on_either_side_of_the_subcommand(self):
        other = str(self.temp / "other")
        for args in (
            ["--root", other, "--json", "--now", "2026-01-01T00:00:00Z", "init"],
            ["init", "--root", other, "--json", "--now", "2026-01-01T00:00:00+00:00"],
            ["line", "--root", other, "list", "--json"],
            ["--root", other, "line", "list", "--json"],
        ):
            with self.subTest(args=args):
                code, out, err = self.invoke(*args)
                self.assertEqual(code, 0, err)
                self.assertIsInstance(json.loads(out), dict)
        self.assertFalse(self.root.exists(), "--root must win over CROSSCHECK_ROOT")

    def test_default_root_is_under_the_working_directory(self):
        del os.environ["CROSSCHECK_ROOT"]
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.temp)
        self.assertEqual(self.ok("init")["root"], str(self.temp / ".crosscheck"))

    def test_clock_is_validated_on_every_command(self):
        self.ok("init")
        for value in ("2026-01-01T00:00:00", "2026-01-01", "soon", "", "2026-01-01T00:00:00+02:00"):
            with self.subTest(value=value):
                self.refused("line", "list", "--now", value)
        os.environ["CROSSCHECK_NOW"] = "2026-01-01T00:00:00"
        self.refused("line", "list")
        self.ok("line", "list", "--now", "2026-01-01T00:00:00Z")

    def test_format_utc(self):
        moment = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        self.assertEqual(format_utc(moment), "2026-01-02T03:04:05Z")

    def test_argument_errors_exit_2(self):
        self.refused(code=2)
        self.refused("line", code=2)
        self.refused("nonsense", code=2)

    def test_module_entry_point(self):
        done = subprocess.run(
            [sys.executable, "-m", "crosscheck", "init", "--json"],
            cwd=REPO, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["root"], str(self.root))

    def test_human_output(self):
        task_id = self.new_task()
        for args in (["line", "list"], ["task", "list"], ["task", "show", task_id]):
            code, out, _ = self.invoke(*args)
            self.assertEqual(code, 0)
            self.assertIn(self.line_id, out)


class LineAndTaskTests(CliTestCase):
    def test_lifecycle(self):
        task_id = self.new_task()
        expected = {
            "task_id": task_id, "line_id": self.line_id, "question": "Q?", "decision_for": "D",
            "author": "alice", "status": "open", "scheduled": False, "schedule_id": None,
            "late": False,
        }
        self.assertEqual(self.ok("task", "list"), {"tasks": [expected]})
        self.assertEqual(self.ok("task", "show", task_id),
                         {"task": expected, "sources": [], "reports": []})
        self.assertEqual(self.ok("line", "list"), {"lines": [{
            "line_id": self.line_id, "title": "T", "goal": "G", "status": "open",
            "parent_line_id": None, "parent_report_id": None, "parent_finding_id": None,
        }]})

        self.assertEqual(self.ok("line", "close", self.line_id),
                         {"line_id": self.line_id, "status": "closed"})
        self.refused("line", "close", self.line_id)
        self.refused("task", "create", "--line", self.line_id, "--question", "Q",
                     "--decision-for", "D")
        self.refused("fetch", task_id, "http://127.0.0.1:1/", "--allow-loopback")

    def test_task_list_filters_by_line(self):
        self.new_task()
        other = self.ok("line", "create", "--title", "T2", "--goal", "G2")["line_id"]
        self.assertEqual(self.ok("task", "list", "--line", other), {"tasks": []})
        self.assertEqual(len(self.ok("task", "list", "--line", self.line_id)["tasks"]), 1)

    def test_blank_and_unknown_values_are_refused(self):
        self.new_task()
        self.refused("line", "create", "--title", " ", "--goal", "G")
        self.refused("line", "create", "--title", "T", "--goal", "")
        self.refused("task", "create", "--line", self.line_id, "--question", " ",
                     "--decision-for", "D")
        self.refused("task", "create", "--line", "nope", "--question", "Q", "--decision-for", "D")
        self.refused("task", "list", "--line", "nope")
        self.refused("task", "show", "nope")
        self.refused("line", "close", "nope")


if __name__ == "__main__":
    unittest.main()
