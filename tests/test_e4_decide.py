import json
import sys
from pathlib import Path

from helpers import CLITest, derived, guess, report, review

RULES = [{"id": "R1", "when": "w", "action": "follow_up"},
         {"id": "R2", "when": "w", "action": "fork_line"}]


def charter(**changes):
    return {"goal": "g", "in_scope": [], "out_of_scope": [], "follow_up_rules": RULES,
            "finished_when": "f", "must_escalate": [], "max_output_tokens": 1000, **changes}


def decision(action, source=None, **changes):
    extra = {"follow_up": {"question": "Next?", "decision_for": "D"},
             "fork_line": {"fork_title": "Child", "fork_goal": "CG"},
             "escalate": {"reason": "because"}, "stop": {"reason": "because"}}.get(action, {})
    rule = "R1" if source else "goal"
    return {"action": action, "rule_id": rule, "source_report_id": source, "rationale": "r",
            **extra, **changes}


class CharteredTest(CLITest):
    def setUp(self):
        super().setUp()
        self.line_id = self.line()
        self.events = self.tmp / "events.jsonl"
        script = self.tmp / "notify.py"
        script.write_text(f"import sys\nopen({str(self.events)!r}, 'a')"
                          ".write(sys.stdin.read() + '\\n')\n")
        self.notify = f"{sys.executable} {script}"

    def charter(self, line_id=None, **changes):
        line_id = line_id or self.line_id
        self.ok("charter", "set", line_id, self.file(charter(**changes)))
        self.ok("charter", "approve", line_id)

    def decide(self, *args, **kw):
        return self.ok("decide", self.line_id, self.file(decision(*args, **kw)),
                       "--notify-cmd", self.notify)

    def refuse(self, *args, contains="", **kw):
        return self.refused("decide", self.line_id, self.file(decision(*args, **kw)),
                            contains=contains)

    def sent(self):
        return [json.loads(x) for x in self.events.read_text().splitlines()] \
            if self.events.exists() else []

    def schedule(self):
        sid = self.ok("schedule", "create", "--line", self.line_id, "--question", "q",
                      "--decision-for", "d", "--cadence", "daily", "--at", "09:00")["schedule_id"]
        self.ok("schedule", "approve", sid)
        return sid

    def schedule_state(self):
        row = self.ok("schedule", "list")["schedules"][0]
        return row["status"], row["pause_reason"]

    def counters(self):
        out = self.ok("charter", "show", self.line_id)
        return (out["rounds_since_checkin"], out["output_tokens_since_checkin"],
                out["empty_rounds_streak"])

    def resume(self, checkin_id):
        return self.ok("checkin", "approve", checkin_id, "--action", "continue")


class CharterTest(CharteredTest):
    def set(self, **changes):
        out = self.ok("charter", "set", self.line_id, self.file(charter(**changes)))
        return out["status"], out["approval_reset"]

    def test_validation_and_defaults(self):
        for bad in ({"goal": ""}, {"follow_up_rules": []}, {"in_scope": "x"}, {"max_rounds": 0},
                    {"max_rounds": True}, {"max_output_tokens": None}, {"max_open_questions": 1.5},
                    {"follow_up_rules": RULES + RULES[:1]}, {"must_escalate": None},
                    {"follow_up_rules": [{"id": "x", "when": "w", "action": "nap"}]}):
            with self.subTest(bad):
                self.refused("charter", "set", self.line_id, self.file(charter(**bad)))
        self.refused("charter", "show", self.line_id)
        self.set()
        shown = self.ok("charter", "show", self.line_id)["charter"]
        self.assertEqual((shown["max_rounds"], shown["max_open_questions"]), (5, 3))

    def test_approval_reset_rule(self):
        self.assertEqual(self.set(), ("pending_approval", False))
        self.ok("charter", "approve", self.line_id)
        self.refused("charter", "approve", self.line_id)
        self.assertEqual(self.set(), ("active", False))
        self.assertEqual(self.set(max_rounds=5), ("active", False))
        self.assertEqual(self.set(max_rounds=2, max_output_tokens=9), ("active", False))
        for loosen in ({"max_rounds": 3, "max_output_tokens": 9},
                       {"max_rounds": 1, "max_output_tokens": 10},
                       {"max_rounds": 2, "max_output_tokens": 9, "in_scope": ["x"]}):
            with self.subTest(loosen):
                self.assertEqual(self.set(**loosen), ("pending_approval", True))
                self.set(max_rounds=2, max_output_tokens=9)
                self.ok("charter", "approve", self.line_id)

    def test_pause_cannot_bypass_approval(self):
        self.refused("charter", "pause", self.line_id)
        self.charter()
        self.ok("charter", "pause", self.line_id)
        self.refused("charter", "pause", self.line_id)
        self.assertEqual(self.set(max_rounds=99), ("pending_approval", False))
        self.refuse("follow_up")


class DecideTest(CharteredTest):
    def test_requires_open_line_and_active_charter(self):
        self.refuse("follow_up", contains="no active charter")
        self.charter()
        self.ok("line", "close", self.line_id)
        self.refuse("follow_up", contains="not open")

    def test_provenance(self):
        self.charter()
        self.refuse("follow_up", rule_id="R1")
        self.refuse("fork_line")
        self.refuse("emit_report")
        self.refuse("synthesize")
        elsewhere = self.approved(self.line("Other"))
        self.refuse("follow_up", elsewhere, contains="not an approved report")
        rid = self.approved(self.line_id)
        self.refuse("follow_up", contains="must cite")
        self.refuse("follow_up", rid, rule_id="goal")
        self.refuse("fork_line", rid, rule_id="nope")
        self.refuse("fork_line", rid, parent_finding_id="nope")
        self.refuse("escalate", "rep_x")
        for bad in ({"rationale": ""}, {"question": " "}, {"found_new": None}, {"rule_id": None}):
            self.refuse("follow_up", rid, **bad)
        self.refuse("nap", rid)
        self.refuse("stop", rid, reason="")

    def test_follow_up_and_synthesize(self):
        self.charter()
        out = self.decide("follow_up")
        self.assertEqual((out["action"], out["stop_reason"], out["line_status"]),
                         ("follow_up", None, "open"))
        self.assertIsNotNone(out["created_task_id"])
        rid = self.approved(self.line_id)
        self.decide("synthesize", rid)
        task = self.ok("task", "list")["tasks"][-1]
        self.assertEqual((task["question"], task["decision_for"]),
                         ("Synthesize approved reports", "Goal"))
        self.assertEqual(self.sent(), [])

    def test_fork(self):
        self.charter()
        rid = self.approved(self.line_id)
        out = self.decide("fork_line", rid, parent_finding_id="G")
        self.assertEqual((out["stop_reason"], out["fork_status"], out["line_status"]),
                         ("forked", "pending_approval", "open"))
        child = self.ok("line", "list")["lines"][-1]
        self.assertEqual(
            [child[k] for k in ("line_id", "status", "parent_line_id", "parent_report_id",
                                "parent_finding_id")],
            [out["forked_line_id"], "pending_approval", self.line_id, rid, "G"])
        event, = self.sent()
        self.assertEqual((event["event"], event["line_id"], event["parent_line_id"]),
                         ("line_forked", child["line_id"], self.line_id))
        self.assertIn(out["checkin_id"], event["reply_cmd"])
        got = self.ok("checkin", "approve", out["checkin_id"], "--action", "drop")
        self.assertEqual((got["line_id"], got["line_status"]), (child["line_id"], "stopped"))

    def test_emit_report(self):
        self.charter()
        rid = self.approved(self.line_id, report(guess("G"), derived("D", "G"),
                                                 not_found=["price"]))
        self.decide("fork_line", rid)
        out = self.decide("emit_report", rid, title="Brief")
        self.assertEqual((out["stop_reason"], out["line_status"], out["checkin_id"]),
                         ("finished", "closed", None))
        path = Path(out["report_path"])
        self.assertEqual(path, self.root / "reports" / f"{self.line_id}-brief.md")
        data = json.loads(path.with_suffix(".json").read_text())
        self.assertEqual(list(data), ["line_id", "title", "findings", "sources", "unknowns",
                                      "forked_lines", "metrics"])
        self.assertEqual((data["title"], data["unknowns"]), ("Brief", ["price"]))
        self.assertEqual([f["effective_mark"] for f in data["findings"]], ["guess", "guess"])
        self.assertIn("no stronger than a guess", path.read_text())
        self.assertEqual([e["event"] for e in self.sent()],
                         ["line_forked", "report_ready", "line_finished"])

    def test_escalate_and_continue(self):
        self.charter()
        self.schedule()
        out = self.decide("escalate")
        self.assertEqual((out["stop_reason"], out["line_status"]), ("escalated", "paused"))
        self.assertEqual(self.schedule_state(), ("paused", "line_paused_or_limit"))
        self.assertEqual(self.sent()[0]["event"], "checkin_needed")
        self.assertEqual(self.resume(out["checkin_id"])["line_status"], "open")
        self.assertEqual(self.schedule_state(), ("active", None))

    def test_stop_is_final(self):
        self.charter()
        self.schedule()
        out = self.decide("stop")
        self.assertEqual((out["stop_reason"], out["line_status"]), ("stopped", "stopped"))
        self.assertEqual(self.ok("checkin", "list")["checkins"][0]["kind"], "info")
        self.assertEqual(self.sent()[0]["event"], "line_stopped")
        self.assertEqual(self.resume(out["checkin_id"])["line_status"], "stopped")
        self.assertEqual(self.schedule_state()[0], "paused")

    def test_manually_paused_schedule_stays_paused_on_continue(self):
        self.charter()
        self.ok("schedule", "pause", self.schedule())
        self.resume(self.decide("escalate")["checkin_id"])
        self.assertEqual(self.schedule_state(), ("paused", "manual"))

    def test_continue_does_not_reopen_a_closed_line(self):
        self.charter()
        out = self.decide("escalate")
        self.ok("line", "close", self.line_id)
        self.assertEqual(self.resume(out["checkin_id"])["line_status"], "closed")


class BrakeTest(CharteredTest):
    def test_max_rounds_n_allows_n_rounds(self):
        self.charter(max_rounds=2)
        self.assertIsNone(self.decide("follow_up", self.approved(self.line_id))["stop_reason"])
        self.assertEqual(self.counters()[0], 1)
        second = self.approved(self.line_id)
        tasks = len(self.ok("task", "list")["tasks"])
        out = self.decide("follow_up", second)
        self.assertEqual((out["action"], out["stop_reason"], out["created_task_id"],
                          out["line_status"]), ("escalate", "limit_rounds", None, "paused"))
        self.assertEqual(len(self.ok("task", "list")["tasks"]), tasks)
        self.resume(out["checkin_id"])
        self.assertEqual(self.counters(), (0, 0, 0))
        self.assertIsNone(self.decide("follow_up", second)["stop_reason"])
        self.assertEqual(self.counters()[0], 0, "a report is only counted once")

    def test_non_creating_actions_ignore_the_round_brake(self):
        self.charter(max_rounds=1)
        self.assertEqual(self.decide("emit_report", self.approved(self.line_id))["stop_reason"],
                         "finished")

    def test_two_empty_rounds(self):
        self.charter()
        self.schedule()
        first = self.approved(self.line_id)
        self.decide("follow_up", first, found_new=False)
        self.decide("follow_up", first, found_new=False)
        self.assertEqual(self.counters(), (1, 0, 1))
        out = self.decide("emit_report", self.approved(self.line_id), found_new=False)
        self.assertEqual((out["action"], out["stop_reason"], out["line_status"],
                          out["created_task_id"], out["report_path"]),
                         ("stop", "two_empty_rounds", "stopped", None, None))
        self.assertEqual(self.sent()[-1]["event"], "line_stopped")
        self.assertEqual(self.schedule_state(), ("paused", "line_paused_or_limit"))
        self.assertEqual(self.resume(out["checkin_id"])["line_status"], "open")

    def test_found_new_resets_the_streak(self):
        self.charter()
        for found_new in (False, True, False):
            self.decide("synthesize", self.approved(self.line_id), found_new=found_new)
        self.assertEqual(self.counters(), (3, 0, 1))

    def test_open_question_refusal_rolls_back_the_round(self):
        self.charter(max_open_questions=1)
        rid = self.approved(self.line_id)
        self.task(self.line_id)
        self.refuse("follow_up", rid, found_new=False, contains="limit_open_questions")
        self.assertEqual(self.counters(), (0, 0, 0))
        self.refused("task", "create", "--line", self.line_id, "--question", "q",
                     "--decision-for", "d", contains="limit_open_questions")
        self.assertEqual(self.decide("fork_line", rid)["stop_reason"], "forked")

    def test_token_brake_beats_round_brake_in_decide(self):
        self.ok("tokens", "record", "--line", self.line_id, "--role", "writer",
                "--tokens-out", 50)
        self.charter(max_rounds=1, max_output_tokens=50)
        out = self.decide("follow_up", self.approved(self.line_id))
        self.assertEqual((out["action"], out["stop_reason"]), ("escalate", "limit_tokens"))

    def test_quiet_report_is_not_a_round(self):
        self.charter()
        task_id = self.task(self.line_id)
        rid = self.submit(task_id, report(guess("G")), "--no-changed")
        self.review(task_id, review(("G", "holds")))
        self.decide("follow_up", rid, found_new=False)
        self.assertEqual(self.counters(), (0, 0, 0))

    def record(self, *extra, line_id=None):
        return self.ok("tokens", "record", "--line", line_id or self.line_id, "--role", "writer",
                       *extra, "--notify-cmd", self.notify)

    def test_token_record_brake(self):
        self.schedule()
        self.assertFalse(self.record()["limit_tripped"], "no charter, no brake")
        self.charter(max_output_tokens=100)
        self.assertFalse(self.record("--tokens-out", 99)["limit_tripped"])
        out = self.record("--tokens-out", 1)
        self.assertEqual((out["limit_tripped"], out["output_tokens_since_checkin"],
                          out["line_status"]), (True, 100, "paused"))
        self.assertEqual(self.schedule_state(), ("paused", "line_paused_or_limit"))
        self.assertEqual(self.sent()[0]["event"], "checkin_needed")
        self.assertFalse(self.record("--tokens-out", 1)["limit_tripped"], "already paused")
        self.resume(out["checkin_id"])
        self.assertEqual(self.counters(), (0, 0, 0))
        for unknown in ([], ["--tokens-out", "null"]):
            out = self.record(*unknown)
            self.assertTrue(out["limit_tripped"])
            self.resume(out["checkin_id"])

    def test_token_record_validation(self):
        base = ("tokens", "record", "--line", self.line_id, "--role", "writer")
        for bad in (("--tokens-out", "-5"), ("--tokens-in", "-1"), ("--duration-ms", "-1"),
                    ("--cost-usd", "nan"), ("--task", "task_x"),
                    ("--task", self.task(self.line("Other"))), ("--notify-timeout", "0")):
            self.refused(*base, *bad)
        self.refused(*base, "--tokens-out", "many", code=2)


class NotifyAndMetricsTest(CharteredTest):
    def test_broken_notifiers_never_block(self):
        self.charter()
        for i, (command, status, code) in enumerate((
            ("/no/such/program", "failed", None), ("'unbalanced", "failed", None),
            ("sh -c 'exit 3'", "failed", 3), ("sh -c 'sleep 30 & sleep 30'", "timeout", None),
        )):
            with self.subTest(command):
                out = self.ok("decide", self.line_id, self.file(decision("escalate")),
                              "--notify-cmd", command, "--notify-timeout", "0.5")
                self.assertEqual(out["stop_reason"], "escalated")
                self.assertEqual(self.sql("SELECT status, exit_code FROM notifications")[i],
                                 (status, code))
                self.resume(out["checkin_id"])

    def test_payload_fields(self):
        self.charter()
        self.decide("escalate", now=None)
        self.assertEqual(sorted(self.sent()[0]), sorted(
            ["event", "timestamp", "line_id", "task_id", "report_id", "parent_line_id", "title",
             "summary", "recommended_action", "reply_cmd"]))

    def test_metrics_and_status(self):
        empty = self.ok("metrics")
        self.assertEqual((empty["scope"], empty["totals"]["cost_usd"],
                          empty["totals"]["avg_tokens_out_per_report"], empty["by_task"]),
                         ("all", None, 0.0, []))
        self.approved(self.line_id)
        tasks = [self.task(self.line_id) for _ in range(2)]

        def record(role, *extra):
            self.ok("tokens", "record", "--line", self.line_id, "--role", role, *extra)
        record("writer", "--task", tasks[0], "--tokens-out", 10, "--duration-ms", 100,
               "--model", "old", "--cost-usd", 0.5)
        record("reviewer", "--task", tasks[1], "--tokens-out", 5, "--duration-ms", 50)
        record("writer", "--task", tasks[0], "--duration-ms", 100, "--model", "new",
               "--cost-usd", 0.25)
        record("planner", "--duration-ms", 1000)
        got = self.ok("metrics", "--line", self.line_id)
        totals = got["totals"]
        self.assertEqual((totals["duration_ms"], totals["tokens_out"], totals["cost_usd"]),
                         (1250, 15, 0.75))
        self.assertEqual((totals["avg_tokens_out_per_report"],
                          totals["avg_duration_ms_per_task"]), (15.0, 125.0))
        self.assertEqual([(t["task_id"], t["model"], t["cost_usd"]) for t in got["by_task"]],
                         [(tasks[0], "new", 0.75), (tasks[1], "", None)])
        self.assertEqual((got["by_role"]["writer"]["count"],
                          got["by_role"]["reviewer"]["cost_usd"]), (2, None))
        self.assertEqual(self.ok("metrics", "--line", self.line("Other"))["totals"]["tokens_out"],
                         0)
        self.refused("metrics", "--line", "line_x")
        status = self.ok("status", "--line", self.line_id)
        self.assertEqual((status["lines"][0]["open_tasks"], status["lines"][0]["charter_status"],
                          status["open_checkins"], status["active_schedules"]), (2, None, 1, 0))
        self.assertEqual(len(self.ok("status")["lines"]), 2)
