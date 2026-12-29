import json
import shlex
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import QUOTE, PipelineTestCase, derived, guess, sourced

NOW = ("--now", "2026-12-01T08:00:00Z")


class DecideTests(PipelineTestCase):
    def setUp(self):
        super().setUp()
        self.log = self.temp / "events.jsonl"
        script = self.temp / "notify.py"
        script.write_text(f"import sys\nopen({str(self.log)!r}, 'a').write(sys.stdin.read() + '\\n')\n")
        self.notify = shlex.join([sys.executable, str(script)])

    def body(self, action, source=None, **changes):
        extra = {
            "follow_up": {"question": "Next?", "decision_for": "D"},
            "fork_line": {"fork_title": "Child", "fork_goal": "CG"},
            "escalate": {"reason": "Unsafe"}, "stop": {"reason": "Pointless"},
        }.get(action, {})
        rule = "R2" if action == "fork_line" else "R1"
        return {"action": action, "rule_id": rule, "source_report_id": source,
                "rationale": "Because", **extra, **changes}

    def decide(self, action, source=None, **changes):
        path = self.write_json(self.body(action, source, **changes), "decision.json")
        return self.ok("decide", self.line_id, path, "--notify-cmd", self.notify, *NOW)

    def refuse(self, action, source=None, **changes):
        path = self.write_json(self.body(action, source, **changes), "decision.json")
        return self.refused("decide", self.line_id, path)

    def events(self):
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return [json.loads(line) for line in lines]

    def counters(self):
        shown = self.ok("charter", "show", self.line_id)
        return shown["rounds_since_checkin"], shown["empty_rounds_streak"]

    def schedule(self):
        schedule_id = self.ok(
            "schedule", "create", "--line", self.line_id, "--question", "Q", "--decision-for",
            "D", "--cadence", "daily", "--at", "09:00", *NOW)["schedule_id"]
        self.ok("schedule", "approve", schedule_id, *NOW)

    def schedule_state(self):
        [row] = self.ok("schedule", "list", "--line", self.line_id)["schedules"]
        return row["status"], row["pause_reason"]

    def resume(self, checkin_id):
        self.ok("checkin", "approve", checkin_id, "--action", "continue", *NOW)

    def checkin(self, checkin_id):
        return next(c for c in self.ok("checkin", "list")["checkins"]
                    if c["checkin_id"] == checkin_id)

    def test_needs_an_open_line_and_an_active_charter(self):
        self.refuse("stop")
        self.charter()
        self.ok("charter", "pause", self.line_id)
        self.refuse("stop")
        self.ok("charter", "approve", self.line_id)
        self.ok("line", "close", self.line_id)
        self.refuse("stop")

    def test_goal_exception_needs_zero_approved_reports(self):
        self.charter()
        self.refuse("follow_up")
        self.refuse("follow_up", "report_x", rule_id="goal")
        self.refuse("fork_line", rule_id="goal")
        self.refuse("synthesize", rule_id="goal")
        result = self.decide("follow_up", rule_id="goal")
        self.assertEqual({k: v for k, v in result.items() if k != "decision_id"}, {
            "action": "follow_up", "stop_reason": None,
            "created_task_id": self.ok("task", "list")["tasks"][0]["task_id"],
            "forked_line_id": None, "fork_status": None, "report_path": None,
            "checkin_id": None, "line_status": "open"})
        self.assertEqual(self.events(), [])
        self.approved()
        self.refuse("follow_up", rule_id="goal")

    def test_provenance(self):
        elsewhere = self.approved(line_id=self.new_line())
        self.charter()
        report = self.approved()
        self.submit(self.task(), [guess("G")])
        submitted = self.sql("SELECT report_id FROM reports WHERE status = 'submitted'")[0]
        for action in ("follow_up", "fork_line", "synthesize", "emit_report", "escalate", "stop"):
            for source in (elsewhere, submitted["report_id"], "report_x"):
                with self.subTest(action=action, source=source):
                    self.refuse(action, source)
        for action in ("follow_up", "fork_line", "synthesize", "emit_report"):
            self.refuse(action)
        for action in ("follow_up", "fork_line"):
            self.assertIn("no rule", self.refuse(action, report, rule_id="R9"))
        self.refuse("fork_line", report, parent_finding_id="F9")

    def test_invalid_decisions(self):
        self.charter()
        report = self.approved()
        for action, changes in (
            ("dance", {}), ("stop", {"reason": ""}), ("escalate", {"reason": None}),
            ("stop", {"rationale": " "}), ("stop", {"found_new": None}), ("stop", {"rule_id": 1}),
            ("follow_up", {"question": ""}), ("follow_up", {"decision_for": None}),
            ("fork_line", {"fork_title": ""}), ("fork_line", {"fork_goal": None}),
            ("synthesize", {"question": ""}), ("emit_report", {"title": 3}),
            ("stop", {"source_report_id": 3}),
        ):
            with self.subTest(action=action, changes=changes):
                self.refuse(action, **{"source": report, **changes} if "source_report_id"
                            not in changes else changes)
        body = self.body("stop")
        del body["source_report_id"]
        self.refused("decide", self.line_id, self.write_json(body))

    def test_synthesize_defaults(self):
        self.charter()
        result = self.decide("synthesize", self.approved())
        task = self.ok("task", "show", result["created_task_id"])["task"]
        self.assertEqual((task["question"], task["decision_for"]),
                         ("Synthesize approved reports", "G"))

    def test_fork(self):
        self.charter()
        self.schedule()
        report = self.approved()
        result = self.decide("fork_line", report, parent_finding_id="G")
        self.assertEqual((result["stop_reason"], result["fork_status"], result["line_status"]),
                         ("forked", "pending_approval", "open"))
        child = self.ok("line", "list")["lines"][-1]
        self.assertEqual(child, {
            "line_id": result["forked_line_id"], "title": "Child", "goal": "CG",
            "status": "pending_approval", "parent_line_id": self.line_id,
            "parent_report_id": report, "parent_finding_id": "G"})
        checkin = self.checkin(result["checkin_id"])
        self.assertEqual((checkin["kind"], checkin["line_id"]),
                         ("fork_approval", child["line_id"]))
        [event] = self.events()
        self.assertEqual((event["event"], event["line_id"], event["parent_line_id"]),
                         ("line_forked", child["line_id"], self.line_id))
        self.assertEqual(self.schedule_state()[0], "active")

    def test_escalate_and_stop(self):
        for action, status, kind, reason, name in (
            ("escalate", "paused", "escalation", "escalated", "checkin_needed"),
            ("stop", "stopped", "info", "stopped", "line_stopped"),
        ):
            with self.subTest(action=action):
                self.line_id = self.new_line()
                self.charter()
                self.schedule()
                result = self.decide(action)
                self.assertEqual((result["line_status"], result["stop_reason"]), (status, reason))
                checkin = self.checkin(result["checkin_id"])
                self.assertEqual((checkin["kind"], checkin["line_id"]), (kind, self.line_id))
                self.assertEqual(self.schedule_state(), ("paused", "line_paused_or_limit"))
                self.assertEqual([e["event"] for e in self.events()], [name])

    def test_emit_report(self):
        self.charter()
        task_id = self.task()
        report = self.submit(task_id, [
            sourced("F1", self.source(task_id)), guess("G"), derived("D", "F1", "G")])
        self.review(task_id, {"F1": "holds"})
        child = self.decide("fork_line", report)["forked_line_id"]
        self.events()
        result = self.decide("emit_report", report)
        self.assertEqual((result["line_status"], result["stop_reason"], result["checkin_id"]),
                         ("closed", "finished", None))
        path = Path(result["report_path"])
        self.assertEqual(path, self.root / "reports" / f"{self.line_id}-brief.md")
        self.assertIn(QUOTE, path.read_text())
        brief = json.loads(path.with_suffix(".json").read_text())
        self.assertEqual(set(brief), {"line_id", "title", "findings", "sources", "unknowns",
                                      "forked_lines", "metrics"})
        self.assertEqual(brief["title"], "T")
        self.assertEqual(
            [(f["id"], f["mark"], f["effective_mark"], f["verdict"]) for f in brief["findings"]],
            [("F1", "sourced", "sourced", "holds"), ("G", "guess", "guess", "unchecked"),
             ("D", "derived", "guess", "unchecked")])
        self.assertEqual(len(brief["sources"]), 1)
        self.assertEqual([f["line_id"] for f in brief["forked_lines"]], [child])
        self.assertEqual([e["event"] for e in self.events()], ["report_ready", "line_finished"])

    def test_failed_brief_leaves_nothing_behind(self):
        self.charter()
        report = self.approved()
        real = Path.write_bytes

        def fail_on_json(path, data):
            if path.suffix == ".json":
                raise OSError("disk full")
            return real(path, data)

        with mock.patch.object(Path, "write_bytes", fail_on_json):
            self.assertIn("disk full", self.refuse("emit_report", report))

    def test_round_limit_counts_each_report_once(self):
        self.charter(max_rounds=1)
        self.schedule()
        report = self.approved()
        halted = self.decide("follow_up", report)
        self.assertEqual(
            (halted["action"], halted["stop_reason"], halted["created_task_id"],
             halted["line_status"]), ("escalate", "limit_rounds", None, "paused"))
        self.assertEqual(self.checkin(halted["checkin_id"])["kind"], "limit_rounds")
        self.assertEqual(self.schedule_state(), ("paused", "line_paused_or_limit"))
        self.assertEqual([e["event"] for e in self.events()], ["checkin_needed"])
        self.assertEqual(self.counters(), (1, 0))
        self.resume(halted["checkin_id"])
        self.assertEqual(self.schedule_state()[0], "active")
        self.assertIsNotNone(self.decide("follow_up", report)["created_task_id"])
        self.assertEqual(self.counters(), (0, 0))
        self.assertEqual(self.ok("metrics")["totals"]["rounds"], 1)

    def test_round_limit_still_allows_finishing(self):
        self.charter(max_rounds=1)
        self.assertEqual(self.decide("emit_report", self.approved())["stop_reason"], "finished")

    def test_two_empty_rounds_stop_the_line_whatever_was_asked(self):
        self.charter()
        self.schedule()
        for found_new, streak in ((False, 1), (True, 0), (False, 1)):
            self.decide("fork_line", self.approved(), found_new=found_new)
            self.assertEqual(self.counters()[1], streak)
        self.events()
        result = self.decide("emit_report", self.approved(), found_new=False)
        self.assertEqual(
            (result["action"], result["stop_reason"], result["line_status"],
             result["report_path"]), ("stop", "two_empty_rounds", "stopped", None))
        self.assertEqual(self.checkin(result["checkin_id"])["kind"], "empty_rounds")
        self.assertEqual(self.schedule_state(), ("paused", "line_paused_or_limit"))
        self.assertEqual([e["event"] for e in self.events()], ["line_stopped"])
        self.resume(result["checkin_id"])
        self.assertEqual(self.counters(), (0, 0))

    def test_quiet_reports_do_not_count_as_rounds(self):
        self.charter(max_rounds=1)
        task_id = self.task()
        body = {"question": "Q?", "answer": "A.", "findings": [guess("G")], "confidence": "low",
                "confidence_why": "T", "not_found": [], "next_task": "none needed"}
        report = self.ok("report", "submit", task_id, self.write_json(body),
                         "--no-changed")["report_id"]
        self.review(task_id, {})
        result = self.decide("follow_up", report, found_new=False)
        self.assertIsNotNone(result["created_task_id"])
        self.assertEqual(self.counters(), (0, 0))

    def test_open_question_limit_rolls_back_the_round(self):
        self.charter(max_open_questions=1)
        report = self.approved()
        self.task()
        for action in ("follow_up", "synthesize"):
            self.assertIn("limit_open_questions", self.refuse(action, report, found_new=False))
        self.assertEqual(self.counters(), (0, 0))
        self.assertEqual(self.decide("fork_line", report)["stop_reason"], "forked")

    def test_token_limit_comes_before_the_round_limit(self):
        self.charter(max_rounds=1)
        report = self.approved()
        # Usage recorded while the charter is suspended counts but does not halt the line.
        self.ok("charter", "pause", self.line_id)
        self.ok("tokens", "record", "--line", self.line_id, "--role", "writer",
                "--tokens-out", "1000")
        self.ok("charter", "approve", self.line_id)
        result = self.decide("follow_up", report)
        self.assertEqual((result["action"], result["stop_reason"], result["line_status"]),
                         ("escalate", "limit_tokens", "paused"))
        self.assertEqual(self.checkin(result["checkin_id"])["kind"], "limit_tokens")

    def test_a_broken_notifier_does_not_matter(self):
        self.charter()
        self.notify = "/no/such/program"
        self.assertEqual(self.decide("stop")["stop_reason"], "stopped")
        self.assertEqual(self.sql("SELECT status FROM notifications"), [{"status": "failed"}])


if __name__ == "__main__":
    unittest.main()
