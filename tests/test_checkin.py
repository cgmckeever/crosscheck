import itertools
import unittest
from datetime import datetime, timezone

from _support import PipelineTestCase
from crosscheck.checkins import HALT_KINDS, open_checkin
from crosscheck.schedules import next_slot
from crosscheck.store import Store

NOW = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)  # a Tuesday
STALE = "2026-01-01T09:00:00Z"
KINDS = (*HALT_KINDS, "decision", "info", "fork_approval", "unanswered_decisions")
ACTIONS = ("continue", "approve", "drop")


class CheckinTests(PipelineTestCase):
    def open(self, kind, **ids):
        with Store.open(self.root) as store, store.transaction():
            return open_checkin(store, NOW, line_id=self.line_id, kind=kind, title="T",
                                summary="S", **ids)

    def approve(self, checkin_id, action):
        return self.ok("checkin", "approve", checkin_id, "--action", action,
                       "--now", "2026-12-29T09:00:00Z")

    def set_line(self, status):
        self.sql("UPDATE lines SET status = ? WHERE line_id = ?", status, self.line_id)

    def add_schedule(self, schedule_id, reason, line_id=None):
        self.sql(
            "INSERT INTO schedules (schedule_id, line_id, question, decision_for, cadence, at,"
            " status, pause_reason, next_due_at, created_at)"
            " VALUES (?, ?, 'Q', 'D', 'daily', '09:00', 'paused', ?, ?, ?)",
            schedule_id, line_id or self.line_id, reason, STALE, STALE)

    def active_schedules(self):
        return {row["schedule_id"]: (row["pause_reason"], row["next_due_at"]) for row in
                self.sql("SELECT * FROM schedules WHERE status = 'active'")}

    def test_list_filters_and_order(self):
        first, second = self.open("info"), self.open("decision")
        self.approve(first, "approve")

        def ids(*args):
            return [c["checkin_id"] for c in self.ok("checkin", "list", *args)["checkins"]]

        self.assertEqual(ids(), [first, second])
        self.assertEqual(ids("--status", "open"), [second])
        self.assertEqual(ids("--line", self.line_id, "--status", "resolved"), [first])
        self.assertEqual(ids("--line", self.new_line()), [])
        self.refused("checkin", "list", "--line", "line_x")
        self.refused("checkin", "list", "--status", "done", code=2)

    def test_resolution_is_recorded_once(self):
        checkin_id = self.open("decision")
        self.refused("checkin", "approve", checkin_id, "--action", "maybe", code=2)
        self.refused("checkin", "approve", "checkin_x", "--action", "approve")
        result = self.ok("checkin", "approve", checkin_id, "--action", "drop", "--note", "No")
        self.assertEqual(result, {"checkin_id": checkin_id, "line_id": self.line_id,
                                  "status": "resolved", "action": "drop", "line_status": "open"})
        listed = self.ok("checkin", "list")["checkins"][0]
        self.assertEqual((listed["status"], listed["action"], listed["note"]),
                         ("resolved", "drop", "No"))
        self.assertIn("already resolved",
                      self.refused("checkin", "approve", checkin_id, "--action", "approve"))

    def test_line_status_for_every_kind_and_action(self):
        for kind, action in itertools.product(KINDS, ACTIONS):
            before = "pending_approval" if kind == "fork_approval" else "paused"
            if kind in HALT_KINDS and action == "continue":
                expected = "open"
            elif kind == "fork_approval" and action != "continue":
                expected = {"approve": "open", "drop": "stopped"}[action]
            else:
                expected = before
            with self.subTest(kind=kind, action=action):
                self.set_line(before)
                result = self.approve(self.open(kind), action)
                self.assertEqual(result["line_status"], expected)

    def test_fork_approval_only_moves_a_pending_line(self):
        checkin_id = self.open("fork_approval")
        self.set_line("closed")
        self.assertEqual(self.approve(checkin_id, "approve")["line_status"], "closed")

    def test_continue_after_a_halt_resets_counters_and_resumes_schedules(self):
        for line_id in (self.line_id, self.new_line()):
            self.sql("INSERT INTO charters VALUES (?, 'active', '{}', 5, 900, 2, 1)", line_id)
        self.add_schedule("limit", "line_paused_or_limit")
        self.add_schedule("manual", "manual")
        self.add_schedule("elsewhere", "line_paused_or_limit", line_id)
        self.set_line("paused")
        self.approve(self.open("limit_tokens"), "drop")
        self.assertEqual(self.active_schedules(), {})
        self.approve(self.open("limit_tokens"), "continue")
        # 09:00 today is not strictly later than now, so the next slot is tomorrow.
        self.assertEqual(self.active_schedules(), {"limit": (None, "2026-12-30T09:00:00Z")})
        counters = [tuple(row.values())[3:] for row in
                    self.sql("SELECT * FROM charters ORDER BY line_id = ? DESC", self.line_id)]
        self.assertEqual(counters, [(0, 0, 0, 0), (5, 900, 2, 1)])

    def test_continue_after_unanswered_decisions_resumes_that_schedule(self):
        for schedule_id in ("a", "b"):
            self.add_schedule(schedule_id, "unanswered_decisions")
        self.add_schedule("c", "manual")
        self.approve(self.open("unanswered_decisions", schedule_id="a"), "approve")
        self.assertEqual(self.active_schedules(), {})
        for schedule_id in ("a", "c"):
            self.approve(self.open("unanswered_decisions", schedule_id=schedule_id), "continue")
        self.assertEqual(self.active_schedules(), {"a": (None, "2026-12-30T09:00:00Z")})


class NextSlotTests(unittest.TestCase):
    def test_first_slot_strictly_after(self):
        for cadence, at, weekday, day, expected in (
            ("daily", "09:01", 0, 1, "2026-12-29T09:01"),
            ("daily", "09:00", 0, 1, "2026-12-30T09:00"),
            ("weekly", "09:00", 1, 1, "2027-01-05T09:00"),
            ("weekly", "09:01", 1, 1, "2026-12-29T09:01"),
            ("weekly", "00:00", 6, 1, "2027-01-03T00:00"),
            ("weekly", "23:00", 0, 1, "2027-01-04T23:00"),
            ("monthly", "09:00", 0, 28, "2027-01-28T09:00"),
            ("monthly", "00:00", 0, 1, "2027-01-01T00:00"),
        ):
            with self.subTest(cadence=cadence, at=at, weekday=weekday, day=day):
                slot = next_slot(NOW, cadence=cadence, at=at, weekday=weekday, day=day)
                self.assertEqual(slot.strftime("%Y-%m-%dT%H:%M"), expected)


if __name__ == "__main__":
    unittest.main()
