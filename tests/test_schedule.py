import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from _support import PipelineTestCase, guess
from crosscheck import notify

REPO = Path(__file__).resolve().parent.parent


def day(number, clock="09:00:00"):
    return f"2026-12-{number:02d}T{clock}Z"  # 2026-12-01 is a Tuesday


class ScheduleTestCase(PipelineTestCase):
    def create(self, *extra, line_id=None, cadence="daily", now=day(1, "08:00:00")):
        return self.ok("schedule", "create", "--line", line_id or self.line_id,
                       "--question", "Q?", "--decision-for", "D", "--cadence", cadence,
                       "--at", "09:00", *extra, "--now", now)

    def active(self, *extra, now=day(1, "08:00:00"), **options):
        schedule_id = self.create(*extra, now=now, **options)["schedule_id"]
        self.ok("schedule", "approve", schedule_id, "--now", now)
        return schedule_id

    def act(self, action, schedule_id, *extra, now=day(1, "08:00:00")):
        return self.ok("schedule", action, schedule_id, *extra, "--now", now)

    def tick(self, now):
        return self.ok("tick", "--now", now)

    def show(self, schedule_id):
        return next(s for s in self.ok("schedule", "list")["schedules"]
                    if s["schedule_id"] == schedule_id)


class LifecycleTests(ScheduleTestCase):
    def test_create_by_cadence(self):
        for cadence, extra, due in (
            ("daily", [], day(1)),
            ("weekly", [], day(7)),
            ("weekly", ["--weekday", "6"], day(6)),
            ("monthly", [], day(1)),
            ("monthly", ["--day", "28"], day(28)),
        ):
            with self.subTest(cadence=cadence, extra=extra):
                result = self.create(*extra, cadence=cadence)
                schedule_id = result.pop("schedule_id")
                self.assertEqual(result, {"line_id": self.line_id, "status": "pending_approval",
                                          "next_due_at": due})
                self.assertEqual(self.show(schedule_id), {
                    "schedule_id": schedule_id, "line_id": self.line_id, "question": "Q?",
                    "cadence": cadence, "at": "09:00", "status": "pending_approval",
                    "pause_reason": None, "last_run_at": None, "next_due_at": due})

    def test_invalid_input(self):
        def create(changes, code):
            options = {"--line": self.line_id, "--question": "Q", "--decision-for": "D",
                       "--cadence": "daily", "--at": "09:00", **changes}
            self.refused("schedule", "create", *(x for kv in options.items() for x in kv),
                         code=code)

        for changes, code in (
            ({"--at": "9:00"}, 2), ({"--at": "24:00"}, 2), ({"--at": "09:60"}, 2),
            ({"--at": "09:00\n"}, 2), ({"--cadence": "hourly"}, 2), ({"--pause-after": "0"}, 2),
            ({"--cadence": "weekly", "--weekday": "7"}, 2),
            ({"--cadence": "monthly", "--day": "29"}, 2),
            ({"--cadence": "monthly", "--day": "0"}, 2),
            ({"--weekday": "1"}, 1), ({"--day": "1"}, 1),
            ({"--question": " "}, 1), ({"--decision-for": ""}, 1), ({"--line": "line_x"}, 1),
            ({"--now": "9999-12-31T10:00:00Z"}, 1),
        ):
            with self.subTest(changes=changes):
                create(changes, code)
        self.ok("line", "close", self.line_id)
        create({}, 1)

    def test_transitions(self):
        schedule_id = self.create()["schedule_id"]
        actions = {"approve": "pending_approval", "pause": "active", "resume": "paused"}

        def only(allowed):
            for action in actions.keys() - {allowed}:
                self.refused("schedule", action, schedule_id)

        only("approve")
        self.assertEqual(self.act("approve", schedule_id, now=day(3)),
                         {"schedule_id": schedule_id, "status": "active", "next_due_at": day(4)})
        only("pause")
        self.refused("schedule", "pause", schedule_id, "--reason", " ")
        self.assertEqual(self.act("pause", schedule_id),
                         {"schedule_id": schedule_id, "status": "paused",
                          "pause_reason": "manual"})
        only("resume")
        self.assertEqual(self.act("resume", schedule_id, now=day(9)),
                         {"schedule_id": schedule_id, "status": "active", "next_due_at": day(10)})
        self.assertIsNone(self.show(schedule_id)["pause_reason"])
        self.assertEqual(self.act("pause", schedule_id, "--reason", "Holiday")["pause_reason"],
                         "Holiday")
        for action in actions:
            self.refused("schedule", action, "schedule_x")

    def test_update_always_needs_a_new_approval(self):
        schedule_id = self.create()["schedule_id"]
        for prepare, reset in (([], False), (["approve"], True), (["approve", "pause"], False)):
            with self.subTest(prepare=prepare):
                for action in prepare:
                    self.act(action, schedule_id)
                self.assertEqual(
                    self.act("update", schedule_id, "--question", "New?"),
                    {"schedule_id": schedule_id, "status": "pending_approval",
                     "approval_reset": reset, "next_due_at": day(1)})
                self.assertIsNone(self.show(schedule_id)["pause_reason"])
                self.refused("schedule", "resume", schedule_id)
                self.assertEqual(self.tick(day(2))["created_tasks"], [])

    def test_update_fields(self):
        schedule_id = self.create("--weekday", "4", cadence="weekly")["schedule_id"]
        for extra, due in (
            (["--at", "10:30"], day(4, "10:30:00")),   # keeps Friday
            (["--weekday", "2"], day(2, "10:30:00")),
            (["--cadence", "monthly", "--day", "15"], day(15, "10:30:00")),
            (["--at", "11:00"], day(15, "11:00:00")),  # keeps the 15th
            (["--cadence", "weekly"], day(7, "11:00:00")),  # old weekday is not remembered
        ):
            with self.subTest(extra=extra):
                self.assertEqual(self.act("update", schedule_id, *extra)["next_due_at"], due)
        self.refused("schedule", "update", schedule_id)
        self.refused("schedule", "update", schedule_id, "--day", "3")
        self.refused("schedule", "update", schedule_id, "--question", "")
        self.refused("schedule", "update", "schedule_x", "--question", "Q")

    def test_list_filters_by_line(self):
        other = self.new_line()
        first = self.create()["schedule_id"]
        second = self.create(line_id=other)["schedule_id"]

        def ids(*args):
            return [s["schedule_id"] for s in self.ok("schedule", "list", *args)["schedules"]]

        self.assertEqual(ids(), [first, second])
        self.assertEqual(ids("--line", other), [second])
        self.refused("schedule", "list", "--line", "line_x")


class TickTests(ScheduleTestCase):
    def test_creates_one_scheduled_task_per_slot(self):
        schedule_id = self.active()
        idle = {"now": day(1, "08:59:59"), "created_tasks": [], "skipped_open": [],
                "auto_paused": []}
        self.assertEqual(self.tick(day(1, "08:59:59")), idle)
        result = self.tick(day(1))
        task_id = result["created_tasks"][0]["task_id"]
        self.assertEqual(result["created_tasks"], [
            {"task_id": task_id, "schedule_id": schedule_id, "late": False, "slots_covered": 1}])
        self.assertEqual(self.ok("task", "list")["tasks"], [
            {"task_id": task_id, "line_id": self.line_id, "question": "Q?", "decision_for": "D",
             "author": None, "status": "open", "scheduled": True, "schedule_id": schedule_id,
             "late": False}])
        shown = self.show(schedule_id)
        self.assertEqual((shown["last_run_at"], shown["next_due_at"]), (day(1), day(2)))
        self.assertEqual(self.tick(day(1)), {**idle, "now": day(1)})

    def test_lateness_and_coalescing(self):
        for cadence, now, late, slots in (
            ("daily", day(1, "09:01:00"), False, 1),
            ("daily", day(1, "09:01:01"), True, 1),
            ("daily", day(2, "08:59:59"), True, 1),
            ("daily", day(2), True, 2),
            ("weekly", day(21), True, 3),
            ("monthly", "2027-03-01T09:00:00Z", True, 4),
        ):
            with self.subTest(cadence=cadence, now=now):
                schedule_id = self.active(cadence=cadence)
                created = self.tick(now)["created_tasks"]
                self.assertEqual([(c["late"], c["slots_covered"]) for c in created],
                                 [(late, slots)])
                self.assertGreater(self.show(schedule_id)["next_due_at"], now)
                self.act("pause", schedule_id)

    def test_open_task_skips_the_slot(self):
        schedule_id = self.active()
        task_id = self.tick(day(1))["created_tasks"][0]["task_id"]
        result = self.tick(day(2))
        self.assertEqual((result["created_tasks"], result["skipped_open"]),
                         ([], [{"schedule_id": schedule_id, "open_task_id": task_id}]))
        shown = self.show(schedule_id)
        self.assertEqual((shown["last_run_at"], shown["next_due_at"]), (day(1), day(3)))
        self.submit_as_alice(task_id)
        self.review(task_id, {})
        self.assertEqual(self.tick(day(2))["created_tasks"], [], "a skipped slot is gone")
        self.assertEqual(self.tick(day(3))["created_tasks"][0]["slots_covered"], 1)

    def submit_as_alice(self, task_id):
        self.sql("UPDATE tasks SET author = 'alice' WHERE task_id = ?", task_id)
        self.submit(task_id, [guess("G")])

    def test_unrelated_open_tasks_do_not_block(self):
        self.task()
        self.active()
        self.active()
        self.assertEqual(len(self.tick(day(1))["created_tasks"]), 2)

    def test_only_active_schedules_on_open_lines_fire(self):
        self.create()
        self.act("pause", self.active())
        self.active()
        for status in ("pending_approval", "paused", "stopped", "closed"):
            self.sql("UPDATE lines SET status = ?", status)
            self.assertEqual(self.tick(day(1))["created_tasks"], [])
        self.sql("UPDATE lines SET status = 'open'")
        self.assertEqual(len(self.tick(day(1))["created_tasks"]), 1)

    def test_slots_missed_while_paused_do_not_accrue(self):
        schedule_id = self.active()
        self.act("pause", schedule_id)
        self.act("resume", schedule_id, now=day(5, "10:00:00"))
        self.assertEqual(self.tick(day(5, "10:00:00"))["created_tasks"], [])
        self.assertEqual(self.tick(day(6))["created_tasks"][0]["slots_covered"], 1)

    def test_simultaneous_ticks_create_one_task(self):
        self.active()
        command = [sys.executable, "-m", "crosscheck", "--json", "tick", "--now", day(1)]
        processes = [subprocess.Popen(command, cwd=REPO, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) for _ in range(6)]
        outputs = [process.communicate(timeout=30) for process in processes]
        self.assertEqual([process.returncode for process in processes], [0] * 6, outputs)
        created = [json.loads(out)["created_tasks"] for out, _ in outputs]
        self.assertEqual(sorted(map(len, created)), [0] * 5 + [1])


class AutoPauseTests(ScheduleTestCase):
    def setUp(self):
        super().setUp()
        self.day = 0

    def run_once(self, next_task="Do it"):
        """Tick the next day, then approve every task that creates."""
        self.day += 1
        for created in self.tick(day(self.day))["created_tasks"]:
            task_id = created["task_id"]
            self.sql("UPDATE tasks SET author = 'alice' WHERE task_id = ?", task_id)
            self.submit(task_id, [guess("G")], next_task)
            self.last = self.review(task_id, {})

    def open_checkins(self, kind):
        return [c for c in self.ok("checkin", "list", "--status", "open")["checkins"]
                if c["kind"] == kind]

    def assert_status(self, schedule_id, status, reason=None):
        shown = self.show(schedule_id)
        self.assertEqual((shown["status"], shown["pause_reason"]), (status, reason))

    def test_pauses_at_the_default_streak(self):
        schedule_id = self.active()
        self.run_once()
        self.run_once()
        self.assert_status(schedule_id, "active")
        self.run_once()
        self.assert_status(schedule_id, "paused", "unanswered_decisions")
        [checkin] = self.open_checkins("unanswered_decisions")
        self.assertEqual((checkin["schedule_id"], checkin["line_id"]),
                         (schedule_id, self.line_id))
        self.assertEqual(self.last["checkin_id"],
                         self.open_checkins("decision")[-1]["checkin_id"])
        self.ok("checkin", "approve", checkin["checkin_id"], "--action", "continue",
                "--now", day(9))
        self.assert_status(schedule_id, "active")
        self.assertEqual(self.show(schedule_id)["next_due_at"], day(10))

    def test_an_answer_breaks_the_streak(self):
        schedule_id = self.active("--pause-after", "2")
        self.run_once()
        self.ok("checkin", "approve", self.last["checkin_id"], "--action", "drop")
        self.run_once()
        self.assert_status(schedule_id, "active")
        self.run_once()
        self.assert_status(schedule_id, "paused", "unanswered_decisions")

    def test_none_needed_breaks_the_streak(self):
        schedule_id = self.active("--pause-after", "2")
        for next_task in ("Do it", " None Needed ", "Do it"):
            self.run_once(next_task)
        self.assert_status(schedule_id, "active")

    def test_streaks_are_per_schedule_and_ignore_unscheduled_reports(self):
        first = self.active("--pause-after", "2")
        second = self.active("--pause-after", "2")
        self.run_once()
        self.approved(next_task="Do it")
        for schedule_id in (first, second):
            self.assert_status(schedule_id, "active")

    def test_a_schedule_that_is_not_active_is_left_alone(self):
        schedule_id = self.active("--pause-after", "1")
        task_id = self.tick(day(1))["created_tasks"][0]["task_id"]
        self.sql("UPDATE tasks SET author = 'alice'")
        self.submit(task_id, [guess("G")], "Do it")
        self.act("pause", schedule_id)
        self.review(task_id, {})
        self.assert_status(schedule_id, "paused", "manual")
        self.assertEqual(self.open_checkins("unanswered_decisions"), [])

    def test_chartered_lines_do_not_auto_pause(self):
        self.sql("INSERT INTO charters (line_id, status, body_json) VALUES (?, 'active', '{}')",
                 self.line_id)
        schedule_id = self.active("--pause-after", "1")
        self.run_once()
        self.assert_status(schedule_id, "active")

    def notified(self, command, pause=True):
        """Trigger an auto-pause with this notify command; return the logged attempts."""
        schedule_id = self.active("--pause-after", "1", now=day(self.day + 1, "08:00:00"))
        with mock.patch.dict(os.environ, CROSSCHECK_NOTIFY_CMD=command,
                             CROSSCHECK_NOW=day(self.day + 1)):
            self.run_once("Do it" if pause else "none needed")
        if pause:
            self.assert_status(schedule_id, "paused", "unanswered_decisions")
        rows = self.sql("SELECT status, exit_code FROM notifications ORDER BY seq")
        self.sql("DELETE FROM notifications")
        self.sql("UPDATE schedules SET status = 'paused'")
        return [tuple(row.values()) for row in rows]

    def script(self, body):
        path = self.temp / "notify.py"
        path.write_text(body, encoding="utf-8")
        return f"'{sys.executable}' '{path}'"

    def test_notification_payload(self):
        out = self.temp / "event.json"
        command = self.script(f"import sys\nprint('noise')\n"
                              f"open({str(out)!r}, 'w').write(sys.stdin.read())\n")
        self.assertEqual(self.notified(command, pause=False), [])
        self.assertFalse(out.exists())
        self.assertEqual(self.notified(command), [("sent", 0)])
        event = json.loads(out.read_text())
        self.assertEqual(set(event), {
            "event", "timestamp", "line_id", "task_id", "report_id", "parent_line_id", "title",
            "summary", "recommended_action", "reply_cmd"})
        self.assertEqual((event["event"], event["timestamp"], event["line_id"],
                          event["report_id"], event["parent_line_id"]),
                         ("schedule_paused", day(2), self.line_id, self.last["report_id"], None))
        [checkin] = self.open_checkins("unanswered_decisions")
        self.assertIn(f"checkin approve {checkin['checkin_id']} --action continue",
                      event["reply_cmd"])

    def test_notification_failures_never_block_the_review(self):
        for command, expected in (
            ("", []),
            ("/no/such/program", [("failed", None)]),
            ("'unbalanced", [("failed", None)]),
            (self.script("raise SystemExit(3)"), [("failed", 3)]),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.notified(command), expected)

    def test_slow_notification_is_killed_with_its_children(self):
        marker = self.temp / "survived"
        command = f"/bin/sh -c '(sleep 1; touch {marker}) & wait'"
        with mock.patch.object(notify, "TIMEOUT_SECONDS", 0.2):
            self.assertEqual(self.notified(command), [("timeout", None)])
        time.sleep(1.2)
        self.assertFalse(marker.exists())
