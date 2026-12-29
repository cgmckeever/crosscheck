import datetime as dt
import json
import subprocess
import sys
import unittest

from helpers import REPO, Case

from crosscheck.schedules import next_slot


def at(text):
    return dt.datetime.fromisoformat(text + "+00:00")


class Slots(unittest.TestCase):
    def test_strictly_later(self):
        daily = {"cadence": "daily", "at": "09:00"}
        weekly = {"cadence": "weekly", "at": "09:00", "weekday": 0}
        monthly = {"cadence": "monthly", "at": "09:00", "day": 5}
        for spec, after, expected in (
            (daily, "2026-12-01T08:59:59", "2026-12-01T09:00"),
            (daily, "2026-12-01T09:00:00", "2026-12-02T09:00"),
            (weekly, "2026-12-01T00:00:00", "2026-12-07T09:00"),  # a Tuesday
            (weekly, "2026-12-07T09:00:00", "2026-12-14T09:00"),
            (monthly, "2026-12-05T08:00:00", "2026-12-05T09:00"),
            (monthly, "2026-12-05T09:00:00", "2027-01-05T09:00"),
            (monthly, "2026-01-31T09:00:00", "2026-02-05T09:00"),
        ):
            with self.subTest(spec=spec, after=after):
                self.assertEqual(next_slot(spec, at(after)), at(expected))


class Schedules(Case):
    def setUp(self):
        super().setUp()
        self.ln = self.line()

    def create(self, *extra, line=None, cadence="daily", now="2026-12-01T08:00:00Z"):
        return self.ok(
            "schedule", "create", "--line", line or self.ln, "--question", "Q", "--decision-for", "D",
            "--cadence", cadence, "--at", "09:00", "--now", now, *extra,
        )["schedule_id"]

    def active(self, *extra, **options):
        schedule = self.create(*extra, **options)
        self.ok("schedule", "approve", schedule, "--now", "2026-12-01T08:00:00Z")
        return schedule

    def tick(self, now):
        return self.ok("tick", "--now", now)

    def row(self, schedule):
        return next(s for s in self.ok("schedule", "list")["schedules"] if s["schedule_id"] == schedule)

    def test_validation(self):
        base = ["schedule", "create", "--line", self.ln, "--question", "Q", "--decision-for", "D"]
        for extra in (
            ["--cadence", "daily", "--at", "9:00"], ["--cadence", "daily", "--at", "24:00"],
            ["--cadence", "weekly", "--at", "09:00", "--weekday", "7"],
            ["--cadence", "monthly", "--at", "09:00", "--day", "29"],
            ["--cadence", "daily", "--at", "09:00", "--day", "3"],
        ):
            with self.subTest(extra=extra):
                self.refused(*base, *extra)
        self.refused(*base, "--cadence", "hourly", "--at", "09:00", code=2)
        self.refused(*base, "--cadence", "daily", "--at", "09:00", "--pause-after", "0", code=2)

    def test_status_transitions(self):
        schedule = self.create()
        self.refused("schedule", "pause", schedule)
        self.refused("schedule", "resume", schedule)
        self.ok("schedule", "approve", schedule)
        self.refused("schedule", "approve", schedule)
        self.assertEqual(self.ok("schedule", "pause", schedule)["pause_reason"], "manual")
        out = self.ok("schedule", "update", schedule, "--at", "10:00")
        self.assertEqual((out["status"], out["approval_reset"]), ("pending_approval", False))
        self.refused("schedule", "resume", schedule)
        self.ok("schedule", "approve", schedule)
        out = self.ok("schedule", "update", schedule, "--cadence", "weekly", "--weekday", 2)
        self.assertTrue(out["approval_reset"])
        self.assertEqual(self.ok("schedule", "update", schedule, "--cadence", "daily")["approval_reset"], False)
        self.refused("schedule", "update", schedule)

    def test_missed_slots_do_not_accrue_while_paused(self):
        schedule = self.active()
        self.ok("schedule", "pause", schedule)
        self.assertEqual(self.tick("2026-12-04T09:00:00Z")["created_tasks"], [])
        out = self.ok("schedule", "resume", schedule, "--now", "2026-12-05T09:00:00Z")
        self.assertEqual(out["next_due_at"], "2026-12-06T09:00:00Z")

    def test_tick(self):
        schedule = self.active()
        self.assertEqual(self.tick("2026-12-01T08:59:59Z")["created_tasks"], [])
        made = self.tick("2026-12-01T09:01:00Z")["created_tasks"][0]
        self.assertEqual((made["late"], made["slots_covered"]), (False, 1))
        self.assertEqual(self.tick("2026-12-01T09:01:00Z")["created_tasks"], [])
        self.assertEqual(self.row(schedule)["last_run_at"], "2026-12-01T09:01:00Z")
        skipped = self.tick("2026-12-03T12:00:00Z")
        self.assertEqual(skipped["skipped_open"], [{"schedule_id": schedule, "open_task_id": made["task_id"]}])
        self.assertEqual(self.row(schedule)["next_due_at"], "2026-12-04T09:00:00Z")
        self.assertEqual(self.row(schedule)["last_run_at"], "2026-12-01T09:01:00Z")
        self.approve(self.ln, task=made["task_id"])
        late = self.tick("2026-12-04T09:01:01Z")["created_tasks"][0]
        self.assertEqual((late["late"], late["slots_covered"]), (True, 1))
        task = self.ok("task", "show", late["task_id"])["task"]
        self.assertEqual((task["scheduled"], task["schedule_id"], task["late"]), (True, schedule, True))

    def test_closed_line_never_fires(self):
        self.active()
        self.ok("line", "close", self.ln)
        self.assertEqual(self.tick("2026-12-01T09:00:00Z")["created_tasks"], [])

    def test_concurrent_ticks(self):
        self.active()
        command = [
            sys.executable, "-m", "crosscheck", "--root", str(self.root), "--json", "tick",
            "--now", "2026-12-01T09:00:00Z",
        ]
        workers = [subprocess.Popen(command, cwd=REPO, stdout=subprocess.PIPE) for _ in range(5)]
        outputs = [json.loads(worker.communicate()[0]) for worker in workers]
        self.assertEqual([worker.returncode for worker in workers], [0] * 5)
        self.assertEqual(sum(len(out["created_tasks"]) for out in outputs), 1)

    def cycle(self, day, next_task="Decide"):
        task = self.tick(f"2026-12-{day:02}T09:00:00Z")["created_tasks"][0]["task_id"]
        self.approve(self.ln, task=task, next_task=next_task)

    def test_unanswered_decisions_pause(self):
        schedule = self.active("--pause-after", 2)
        self.cycle(1)
        self.ok("checkin", "approve", self.checkins()[0]["checkin_id"], "--action", "approve")
        self.cycle(2)
        self.cycle(3, "none needed")
        self.cycle(4)
        self.assertEqual(self.row(schedule)["status"], "active")
        self.cycle(5)
        row = self.row(schedule)
        self.assertEqual((row["status"], row["pause_reason"]), ("paused", "unanswered_decisions"))
        checkin = next(c for c in self.checkins() if c["kind"] == "unanswered_decisions")
        self.assertEqual(checkin["schedule_id"], schedule)
        self.ok("checkin", "approve", checkin["checkin_id"], "--action", "continue", "--now", "2026-12-09T09:00:00Z")
        self.assertEqual(self.row(schedule)["next_due_at"], "2026-12-10T09:00:00Z")


if __name__ == "__main__":
    unittest.main()
