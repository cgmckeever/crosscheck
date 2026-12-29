import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone

from crosscheck.schedules import count_slots, next_slot
from crosscheck.store import iso

from helpers import REPO, CLITest, guess, report, review


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


class SlotTest(unittest.TestCase):
    def test_next_slot(self):
        for cadence, extra, now, expected in (
            ("daily", {}, "2026-12-01T08:59:59", "2026-12-01T09:00:00Z"),
            ("daily", {}, "2026-12-01T09:00:00", "2026-12-02T09:00:00Z"),
            ("weekly", {"weekday": 1}, "2026-12-01T08:00:00", "2026-12-01T09:00:00Z"),
            ("weekly", {"weekday": 1}, "2026-12-01T09:00:00", "2026-12-08T09:00:00Z"),
            ("weekly", {"weekday": 0}, "2026-12-01T09:00:00", "2026-12-07T09:00:00Z"),
            ("monthly", {"day": 28}, "2026-12-28T09:00:00", "2027-01-28T09:00:00Z"),
            ("monthly", {"day": 28}, "2027-01-31T09:00:00", "2027-02-28T09:00:00Z"),
            ("monthly", {"day": 1}, "2026-11-30T23:59:00", "2026-12-01T09:00:00Z"),
        ):
            with self.subTest(cadence=cadence, now=now):
                sched = {"cadence": cadence, "at": "09:00", **extra}
                self.assertEqual(iso(next_slot(sched, at(now))), expected)

    def test_count_matches_brute_force(self):
        for cadence in ("daily", "weekly", "monthly"):
            sched = {"cadence": cadence, "at": "09:00", "weekday": 3, "day": 15}
            first = next_slot(sched, at("2026-10-01T00:00:00"))
            for hours in range(0, 24 * 100, 7):
                now, slot, n = first + timedelta(hours=hours), first, 0
                while slot <= now:
                    slot, n = next_slot(sched, slot), n + 1
                self.assertEqual(count_slots(sched, first, now), n)


class ScheduleTest(CLITest):
    def setUp(self):
        super().setUp()
        self.line_id = self.line()

    def create(self, *extra, now="2026-12-01T08:00:00Z"):
        args = {"--cadence": "daily", "--at": "09:00"}
        args.update(zip(extra[::2], extra[1::2]))
        flat = [x for pair in args.items() for x in pair]
        return ["schedule", "create", "--line", self.line_id, "--question", "Changed?",
                "--decision-for", "D", *flat, "--now", now]

    def active(self, *extra):
        sid = self.ok(*self.create(*extra))["schedule_id"]
        self.ok("schedule", "approve", sid, "--now", "2026-12-01T08:00:00Z")
        return sid

    def tick(self, now):
        return self.ok("tick", "--now", now)

    def get(self, sid):
        return next(s for s in self.ok("schedule", "list", "--line", self.line_id)["schedules"]
                    if s["schedule_id"] == sid)

    def finish(self, task_id, next_task="Decide", *extra):
        self.submit(task_id, report(guess("G"), next_task=next_task), "--author", "alice", *extra)
        return self.review(task_id, review(("G", "holds")))

    def test_input_validation(self):
        for extra in (("--at", "9:00"), ("--at", "24:00"), ("--at", "09:60"), ("--weekday", 1),
                      ("--day", 1), ("--cadence", "weekly", "--weekday", 7),
                      ("--cadence", "monthly", "--day", 29), ("--cadence", "monthly", "--day", 0),
                      ("--pause-after", 0)):
            with self.subTest(extra):
                self.refused(*self.create(*extra))
        self.refused(*self.create("--cadence", "hourly"), code=2)

    def test_status_transitions(self):
        sid = self.ok(*self.create())["schedule_id"]
        for wrong in ("pause", "resume"):
            self.refused("schedule", wrong, sid)
        self.assertFalse(self.ok("schedule", "update", sid, "--at", "10:00")["approval_reset"])
        self.ok("schedule", "approve", sid)
        self.refused("schedule", "approve", sid)
        self.refused("schedule", "resume", sid)
        self.assertEqual(self.ok("schedule", "pause", sid)["pause_reason"], "manual")
        self.refused("schedule", "pause", sid)
        out = self.ok("schedule", "update", sid, "--cadence", "weekly", "--weekday", 4)
        self.assertEqual((out["status"], out["approval_reset"]), ("pending_approval", False))
        self.refused("schedule", "resume", sid)
        self.ok("schedule", "approve", sid)
        self.assertTrue(self.ok("schedule", "update", sid, "--question", "x")["approval_reset"])

    def test_missed_slots_do_not_accrue_while_paused(self):
        sid = self.active()
        self.ok("schedule", "pause", sid, "--now", "2026-12-01T08:30:00Z")
        self.assertEqual(self.tick("2026-12-05T10:00:00Z")["created_tasks"], [])
        out = self.ok("schedule", "resume", sid, "--now", "2026-12-05T10:00:00Z")
        self.assertEqual(out["next_due_at"], "2026-12-06T09:00:00Z")
        self.assertEqual(self.tick("2026-12-06T09:00:00Z")["created_tasks"][0]["slots_covered"], 1)

    def test_lateness_boundary_and_idempotence(self):
        sid = self.active()
        self.assertEqual(self.tick("2026-12-01T08:59:59Z")["created_tasks"], [])
        made = self.tick("2026-12-01T09:01:00Z")["created_tasks"]
        self.assertEqual([(m["late"], m["slots_covered"]) for m in made], [(False, 1)])
        self.assertEqual(self.tick("2026-12-01T09:01:00Z")["created_tasks"], [])
        self.assertEqual(self.get(sid)["last_run_at"], "2026-12-01T09:01:00Z")
        self.finish(made[0]["task_id"], "none needed")
        self.assertTrue(self.tick("2026-12-02T09:01:01Z")["created_tasks"][0]["late"])
        task = self.ok("task", "list")["tasks"][-1]
        self.assertEqual((task["scheduled"], task["schedule_id"], task["late"]), (True, sid, True))

    def test_open_task_skips_and_advances(self):
        sid = self.active()
        task_id = self.tick("2026-12-01T09:00:00Z")["created_tasks"][0]["task_id"]
        out = self.tick("2026-12-03T09:00:00Z")
        self.assertEqual((out["created_tasks"], out["skipped_open"], out["auto_paused"]),
                         ([], [{"schedule_id": sid, "open_task_id": task_id}], []))
        self.assertEqual(self.get(sid)["next_due_at"], "2026-12-04T09:00:00Z")

    def test_closed_line_never_fires(self):
        self.active()
        self.ok("line", "close", self.line_id)
        self.assertEqual(self.tick("2026-12-02T09:00:00Z")["created_tasks"], [])

    def test_concurrent_ticks_create_one_task(self):
        self.active()
        cmd = [sys.executable, "-m", "crosscheck", "--root", str(self.root), "tick", "--now",
               "2026-12-01T09:00:00Z"]
        running = [subprocess.Popen(cmd, cwd=REPO, stdout=subprocess.DEVNULL) for _ in range(6)]
        self.assertEqual([p.wait() for p in running], [0] * 6)
        self.assertEqual(len(self.ok("task", "list")["tasks"]), 1)

    def run_day(self, day, next_task="Decide"):
        made = self.tick(f"2026-12-{day:02}T09:00:00Z")["created_tasks"]
        return self.finish(made[0]["task_id"], next_task)

    def test_unanswered_decisions_pause_and_continue(self):
        sid = self.active()
        self.run_day(1)
        self.run_day(2)
        self.assertEqual(self.get(sid)["status"], "active")
        self.run_day(3)
        self.assertEqual(self.get(sid)["pause_reason"], "unanswered_decisions")
        item = self.ok("checkin", "list")["checkins"][-1]
        self.assertEqual((item["kind"], item["schedule_id"]), ("unanswered_decisions", sid))
        self.ok("checkin", "approve", item["checkin_id"], "--action", "continue",
                "--now", "2026-12-05T09:00:00Z")
        self.assertEqual((self.get(sid)["status"], self.get(sid)["next_due_at"]),
                         ("active", "2026-12-06T09:00:00Z"))

    def test_answer_or_none_needed_breaks_the_streak(self):
        sid = self.active("--pause-after", 2)
        answered = self.run_day(1)["checkin_id"]
        self.ok("checkin", "approve", answered, "--action", "approve")
        self.run_day(2)
        self.run_day(3, "none needed")
        self.run_day(4)
        self.assertEqual(self.get(sid)["status"], "active")
        self.run_day(5)
        self.assertEqual(self.get(sid)["status"], "paused")

    def test_schedule_paused_event_is_sent_and_logged(self):
        self.active("--pause-after", 1)
        log = self.tmp / "event.json"

        os.environ["CROSSCHECK_NOTIFY_CMD"] = f"tee {log}"
        self.run_day(1)
        self.assertIn('"schedule_paused"', log.read_text())
        self.assertEqual(self.sql("SELECT event, status, exit_code FROM notifications"),
                         [("schedule_paused", "sent", 0)])
