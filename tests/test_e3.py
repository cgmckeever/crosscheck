"""Unit tests for Epic 3: fake-clock scheduler, approval gate, atomic concurrent tick, and auto-pause."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

from tests.helpers import REPO_ROOT, make_temp_workspace, run_cli, run_cli_json, write_json


class TestEpic3(unittest.TestCase):
    def setUp(self) -> None:
        self._td, self.tmp, self.root = make_temp_workspace()
        run_cli_json(["init"], root=self.root)
        self.line_id = run_cli_json(
            ["line", "create", "--title", "E3 Line", "--goal", "Scheduled checks"],
            root=self.root,
        )["line_id"]

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_schedule_lifecycle_approval_reset_and_coalescing_tick(self) -> None:
        sched = run_cli_json(
            [
                "--now",
                "2026-01-01T08:00:00Z",
                "schedule",
                "create",
                "--line",
                self.line_id,
                "--question",
                "Daily check?",
                "--decision-for",
                "Ops",
                "--cadence",
                "daily",
                "--at",
                "09:00",
            ],
            root=self.root,
        )
        sid = sched["schedule_id"]
        self.assertEqual(sched["status"], "pending_approval")
        self.assertEqual(sched["next_due_at"], "2026-01-01T09:00:00Z")

        # Pending schedule never fires on tick
        t0 = run_cli_json(["--now", "2026-01-01T10:00:00Z", "tick"], root=self.root)
        self.assertEqual(t0["created_tasks"], [])

        # Approve at 10:00 -> next_due_at strictly > now (next day 09:00; missed slot does not accrue)
        app = run_cli_json(["--now", "2026-01-01T10:00:00Z", "schedule", "approve", sid], root=self.root)
        self.assertEqual(app["status"], "active")
        self.assertEqual(app["next_due_at"], "2026-01-02T09:00:00Z")

        # Pause -> Update -> Resume bypass MUST be blocked (update resets to pending_approval!)
        paused = run_cli_json(["--now", "2026-01-01T11:00:00Z", "schedule", "pause", sid], root=self.root)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["pause_reason"], "manual")

        upd = run_cli_json(
            ["--now", "2026-01-01T11:30:00Z", "schedule", "update", sid, "--question", "Updated check?"],
            root=self.root,
        )
        self.assertEqual(upd["status"], "pending_approval")
        self.assertFalse(upd["approval_reset"])

        rc, out, _ = run_cli(["--now", "2026-01-01T11:31:00Z", "schedule", "resume", sid, "--json"], root=self.root)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")

        # Approve again, then update from active -> approval_reset=True
        run_cli_json(["--now", "2026-01-01T12:00:00Z", "schedule", "approve", sid], root=self.root)
        upd2 = run_cli_json(
            ["--now", "2026-01-01T12:05:00Z", "schedule", "update", sid, "--at", "09:00"],
            root=self.root,
        )
        self.assertTrue(upd2["approval_reset"])
        run_cli_json(["--now", "2026-01-01T12:10:00Z", "schedule", "approve", sid], root=self.root)

        # Jump 3 days ahead -> coalesce 3 slots into 1 late task
        tick1 = run_cli_json(["--now", "2026-01-04T09:05:00Z", "tick"], root=self.root)
        self.assertEqual(len(tick1["created_tasks"]), 1)
        ct = tick1["created_tasks"][0]
        self.assertEqual(ct["schedule_id"], sid)
        self.assertTrue(ct["late"])
        self.assertEqual(ct["slots_covered"], 3)

        # Next day tick while task still open -> skipped_open
        tick2 = run_cli_json(["--now", "2026-01-05T09:00:00Z", "tick"], root=self.root)
        self.assertEqual(tick2["created_tasks"], [])
        self.assertEqual(len(tick2["skipped_open"]), 1)
        self.assertEqual(tick2["skipped_open"][0]["open_task_id"], ct["task_id"])

    def test_concurrent_ticks_create_exactly_one_task(self) -> None:
        sched = run_cli_json(
            [
                "--now",
                "2026-02-01T08:00:00Z",
                "schedule",
                "create",
                "--line",
                self.line_id,
                "--question",
                "Race check?",
                "--decision-for",
                "Concurrency",
                "--cadence",
                "daily",
                "--at",
                "09:00",
            ],
            root=self.root,
        )
        run_cli_json(["--now", "2026-02-01T08:05:00Z", "schedule", "approve", sched["schedule_id"]], root=self.root)

        cmd = [
            sys.executable,
            "-m",
            "crosscheck",
            "--root",
            str(self.root),
            "--now",
            "2026-02-01T09:00:00Z",
            "--json",
            "tick",
        ]
        p1 = subprocess.Popen(cmd, cwd=str(REPO_ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(cmd, cwd=str(REPO_ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)

        self.assertEqual(p1.returncode, 0, err1)
        self.assertEqual(p2.returncode, 0, err2)
        d1 = json.loads(out1)
        d2 = json.loads(out2)
        total_created = len(d1["created_tasks"]) + len(d2["created_tasks"])
        self.assertEqual(total_created, 1)

    def test_unanswered_decisions_autopause_and_resume(self) -> None:
        sched = run_cli_json(
            [
                "--now",
                "2026-03-01T08:00:00Z",
                "schedule",
                "create",
                "--line",
                self.line_id,
                "--question",
                "Monitor status?",
                "--decision-for",
                "Ops",
                "--cadence",
                "daily",
                "--at",
                "09:00",
                "--pause-after",
                "2",
            ],
            root=self.root,
        )
        sid = sched["schedule_id"]
        run_cli_json(["--now", "2026-03-01T08:01:00Z", "schedule", "approve", sid], root=self.root)

        rep_file = write_json(
            self.tmp,
            "srep.json",
            {
                "question": "Monitor status?",
                "answer": "Needs follow-up.",
                "findings": [{"id": "f1", "claim": "Observed drift.", "mark": "guess", "load_bearing": True}],
                "confidence": "low",
                "confidence_why": "Preliminary.",
                "not_found": [],
                "next_task": "Investigate drift further",
            },
        )
        rev_file = write_json(
            self.tmp,
            "srev.json",
            {
                "checks": [{"finding_id": "f1", "verdict": "holds", "note": "ok"}],
                "counter_search_note": "Checked.",
                "overall_note": "",
            },
        )

        # Two consecutive scheduled reports with unresolved decision check-ins -> auto-pause!
        for day in ("01", "02"):
            t = run_cli_json(["--now", f"2026-03-{day}T09:00:00Z", "tick"], root=self.root)
            tid = t["created_tasks"][0]["task_id"]
            run_cli_json(["--now", f"2026-03-{day}T09:05:00Z", "report", "submit", tid, str(rep_file), "--author", "w1"], root=self.root)
            run_cli_json(["--now", f"2026-03-{day}T09:10:00Z", "review", "submit", tid, "--reviewer", "r1", str(rev_file)], root=self.root)

        slist = run_cli_json(["schedule", "list", "--line", self.line_id], root=self.root)["schedules"]
        self.assertEqual(slist[0]["status"], "paused")
        self.assertEqual(slist[0]["pause_reason"], "unanswered_decisions")

        chks = run_cli_json(["checkin", "list", "--line", self.line_id, "--status", "open"], root=self.root)["checkins"]
        unans = [c for c in chks if c["kind"] == "unanswered_decisions"]
        self.assertEqual(len(unans), 1)
        self.assertEqual(unans[0]["schedule_id"], sid)

        # Continuing the unanswered_decisions check-in resumes the schedule with next_due_at > now
        run_cli_json(
            ["--now", "2026-03-05T10:00:00Z", "checkin", "approve", unans[0]["checkin_id"], "--action", "continue"],
            root=self.root,
        )
        slist2 = run_cli_json(["schedule", "list", "--line", self.line_id], root=self.root)["schedules"]
        self.assertEqual(slist2[0]["status"], "active")
        self.assertEqual(slist2[0]["next_due_at"], "2026-03-06T09:00:00Z")


if __name__ == "__main__":
    unittest.main()
