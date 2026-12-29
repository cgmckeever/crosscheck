import json
import os
import re
import shlex
import subprocess
import sys
import time
import unittest
from pathlib import Path

from helpers import FACT, REPO, Case, guess, sourced

PY = shlex.quote(sys.executable)


class Charters(Case):
    def test_approval_reset(self):
        line = self.line()
        self.refused("charter", "show", line)
        doc = self.charter(line, max_rounds=4)
        shown = self.ok("charter", "show", line)
        self.assertEqual((shown["status"], shown["charter"]["max_open_questions"]), ("active", 3))

        def put(**fields):
            out = self.ok("charter", "set", line, self.file({**doc, **fields}))
            if out["status"] != "active":
                self.ok("charter", "approve", line)
            return out["approval_reset"]

        self.assertFalse(put())
        self.assertFalse(put(max_rounds=3, max_output_tokens=9000))
        self.assertTrue(put(max_rounds=2, max_output_tokens=9001))
        self.assertTrue(put(max_rounds=1, goal="Other"))
        self.refused("charter", "approve", line)
        self.ok("charter", "pause", line)
        self.refused("charter", "pause", line)
        self.assertEqual(
            self.ok("charter", "set", line, self.file(doc)),
            {"line_id": line, "status": "pending_approval", "approval_reset": False},
        )

    def test_validation(self):
        line = self.line()
        doc = self.charter(line)
        for bad in (
            {"max_rounds": 0}, {"max_rounds": True}, {"max_output_tokens": None}, {"follow_up_rules": []},
            {"follow_up_rules": [{"id": "x", "when": "y", "action": "dance"}]}, {"in_scope": "all"}, {"goal": ""},
        ):
            with self.subTest(bad=bad):
                self.refused("charter", "set", line, self.file({**doc, **bad}))


class Decisions(Case):
    def setUp(self):
        super().setUp()
        self.ln = self.line()

    def decision(self, action="follow_up", report=None, **fields):
        extra = {
            "follow_up": {"question": "Next?", "decision_for": "D"},
            "fork_line": {"fork_title": "Child", "fork_goal": "G"},
            "escalate": {"reason": "Help"},
            "stop": {"reason": "Enough"},
        }.get(action, {})
        return {"action": action, "rule_id": "R1", "source_report_id": report, "rationale": "Why", **extra, **fields}

    def decide(self, *args, **fields):
        return self.ok("decide", self.ln, self.file(self.decision(*args, **fields)))

    def refuse(self, *args, says="", **fields):
        self.refused("decide", self.ln, self.file(self.decision(*args, **fields)), says=says)

    def test_provenance(self):
        self.refuse(rule_id="goal", says="charter")
        self.charter(self.ln)
        self.refuse(rule_id="R1", says="approved report")
        self.refuse("emit_report")
        out = self.decide(rule_id="goal")
        self.assertEqual((out["action"], out["stop_reason"]), ("follow_up", None))
        report = self.approve(self.ln, task=out["created_task_id"])
        self.refuse(rule_id="goal", says="approved report")
        self.refuse(report=report, rule_id="nope", says="rule_id")
        self.refuse(report="rep_x")
        self.refuse(report=report, question=" ")
        self.refuse(report=report, found_new="yes")
        self.refuse("fork_line", report, parent_finding_id="nope")
        missing = self.decision("stop")
        del missing["source_report_id"]
        self.refused("decide", self.ln, self.file(missing))
        self.ok("charter", "pause", self.ln)
        self.refuse(report=report, says="charter")

    def test_actions(self):
        self.charter(self.ln)
        report = self.approve(self.ln, not_found=["Lab two"])
        out = self.decide("synthesize", report)
        task = self.ok("task", "show", out["created_task_id"])["task"]
        self.assertEqual((task["question"], task["decision_for"]), ("Synthesize approved reports", "Find out"))
        out = self.decide("fork_line", report, parent_finding_id="G1")
        self.assertEqual((out["stop_reason"], out["fork_status"], out["line_status"]), ("forked", "pending_approval", "open"))
        child = next(row for row in self.ok("line", "list")["lines"] if row["line_id"] == out["forked_line_id"])
        self.assertEqual(
            (child["status"], child["parent_line_id"], child["parent_report_id"], child["parent_finding_id"]),
            ("pending_approval", self.ln, report, "G1"),
        )
        done = self.ok("checkin", "approve", out["checkin_id"], "--action", "drop")
        self.assertEqual((done["line_id"], done["line_status"]), (child["line_id"], "stopped"))
        out = self.decide("emit_report", report, title="The brief")
        self.assertEqual((out["stop_reason"], out["line_status"]), ("finished", "closed"))
        self.assertIn("# The brief", Path(out["report_path"]).read_text())
        brief = json.loads(Path(out["report_path"]).with_suffix(".json").read_text())
        self.assertEqual(
            list(brief), ["line_id", "title", "findings", "sources", "unknowns", "forked_lines", "metrics"]
        )
        self.assertEqual((brief["unknowns"], brief["forked_lines"]), (["Lab two"], [child["line_id"]]))
        self.assertEqual(brief["metrics"]["rounds"], 1)

    def test_escalate_and_stop_pause_schedules(self):
        self.charter(self.ln)
        schedule = self.ok(
            "schedule", "create", "--line", self.ln, "--question", "Q", "--decision-for", "D",
            "--cadence", "daily", "--at", "09:00",
        )["schedule_id"]
        self.ok("schedule", "approve", schedule)

        def state():
            row = self.ok("schedule", "list")["schedules"][0]
            return row["status"], row["pause_reason"]

        out = self.decide("escalate")
        self.assertEqual((out["stop_reason"], out["line_status"]), ("escalated", "paused"))
        self.assertEqual(state(), ("paused", "line_paused_or_limit"))
        self.refuse("stop")
        self.ok("checkin", "approve", out["checkin_id"], "--action", "continue")
        self.assertEqual((self.line_status(self.ln), state()[0]), ("open", "active"))
        out = self.decide("stop")
        self.assertEqual((out["stop_reason"], out["line_status"]), ("stopped", "stopped"))
        self.assertEqual(self.checkins()[0]["kind"], "info")
        self.ok("checkin", "approve", out["checkin_id"], "--action", "continue")
        self.assertEqual((self.line_status(self.ln), state()[0]), ("stopped", "paused"))

    def test_continue_does_not_reopen_a_closed_line(self):
        self.charter(self.ln)
        out = self.decide("escalate")
        self.ok("line", "close", self.ln)
        self.assertEqual(
            self.ok("checkin", "approve", out["checkin_id"], "--action", "continue")["line_status"], "closed"
        )

    def test_round_limit_counts_each_report_once(self):
        self.charter(self.ln, max_rounds=1)
        report = self.approve(self.ln)
        out = self.decide(report=report)
        self.assertEqual(
            (out["action"], out["stop_reason"], out["created_task_id"], out["line_status"]),
            ("escalate", "limit_rounds", None, "paused"),
        )
        self.assertEqual(self.ok("status")["lines"][0]["open_tasks"], 0)
        self.ok("checkin", "approve", out["checkin_id"], "--action", "continue")
        self.assertIsNotNone(self.decide(report=report)["created_task_id"])
        self.assertEqual(self.ok("charter", "show", self.ln)["rounds_since_checkin"], 0)

    def test_two_empty_rounds(self):
        self.charter(self.ln)
        first, second = self.approve(self.ln), self.approve(self.ln)
        self.decide(report=first, found_new=False)
        self.decide(report=first, found_new=False)  # the same report never counts twice
        self.assertEqual(self.ok("charter", "show", self.ln)["empty_rounds_streak"], 1)
        out = self.decide("emit_report", second, found_new=False)
        self.assertEqual((out["action"], out["stop_reason"], out["line_status"]), ("stop", "two_empty_rounds", "stopped"))
        self.assertEqual(self.checkins()[0]["kind"], "empty_rounds")
        self.ok("checkin", "approve", out["checkin_id"], "--action", "continue")
        self.assertEqual(self.line_status(self.ln), "open")

    def test_open_question_limit_rolls_back_the_round(self):
        self.charter(self.ln, max_open_questions=1)
        report = self.approve(self.ln)
        self.task(self.ln)
        self.refused("task", "create", "--line", self.ln, "--question", "q", "--decision-for", "d",
                     says="limit_open_questions")
        self.refuse(report=report, says="limit_open_questions")
        self.assertEqual(self.ok("charter", "show", self.ln)["rounds_since_checkin"], 0)

    def test_quiet_report_is_no_round_but_costs_tokens(self):
        self.charter(self.ln, max_output_tokens=100)
        report = self.approve(self.ln, extra=["--no-changed"])
        self.ok("tokens", "record", "--line", self.ln, "--role", "writer", "--tokens-out", 60)
        self.decide(report=report, found_new=False)
        shown = self.ok("charter", "show", self.ln)
        self.assertEqual(
            (shown["rounds_since_checkin"], shown["empty_rounds_streak"], shown["output_tokens_since_checkin"]),
            (0, 0, 60),
        )

    def test_decide_token_brake(self):
        doc = self.charter(self.ln)
        report = self.approve(self.ln)
        self.ok("tokens", "record", "--line", self.ln, "--role", "writer", "--tokens-out", 60)
        self.ok("charter", "set", self.ln, self.file({**doc, "max_output_tokens": 50}))
        out = self.decide(report=report)
        self.assertEqual((out["action"], out["stop_reason"], out["created_task_id"]), ("escalate", "limit_tokens", None))


class Tokens(Case):
    def record(self, line, *extra, role="writer"):
        return self.ok("tokens", "record", "--line", line, "--role", role, *extra)

    def test_brake(self):
        line = self.line()
        self.assertFalse(self.record(line)["limit_tripped"])  # no charter, no limit
        self.charter(line, max_output_tokens=100)
        out = self.record(line, "--tokens-out", 99)
        self.assertEqual((out["limit_tripped"], out["checkin_id"]), (False, None))
        out = self.record(line, "--tokens-out", 1)
        self.assertEqual((out["limit_tripped"], out["line_status"]), (True, "paused"))
        again = self.record(line, "--tokens-out", 5)
        self.assertEqual((again["limit_tripped"], again["output_tokens_since_checkin"]), (False, 105))
        self.ok("checkin", "approve", out["checkin_id"], "--action", "continue")
        out = self.record(line)
        self.assertEqual((out["limit_tripped"], out["output_tokens_since_checkin"]), (True, 0))
        self.refused("tokens", "record", "--line", line, "--role", "writer", "--tokens-out", "-5", code=2)
        self.refused("tokens", "record", "--line", line, "--role", "writer", "--task", self.task(self.line()))

    def test_metrics(self):
        empty = self.ok("metrics")
        self.assertEqual((empty["scope"], empty["by_role"], empty["by_task"]), ("all", {}, []))
        self.assertEqual((empty["totals"]["cost_usd"], empty["totals"]["avg_tokens_out_per_report"]), (None, 0.0))
        line = self.line()
        one, two = self.task(line), self.task(line)
        self.approve(line, task=one)
        self.record(line, "--task", one, "--tokens-out", 10, "--duration-ms", 100, "--cost-usd", 0.5, "--model", "a")
        self.record(line, "--task", one, "--tokens-out", 20, "--duration-ms", 200, "--model", "b", role="reviewer")
        self.record(line, "--task", two, "--tokens-out", 30, "--duration-ms", 300)
        self.record(line, "--duration-ms", 1000, role="planner")
        got = self.ok("metrics", "--line", line)
        self.assertEqual((got["totals"]["tokens_out"], got["totals"]["cost_usd"]), (60, 0.5))
        self.assertEqual(got["totals"]["avg_tokens_out_per_report"], 60.0)
        self.assertEqual(got["totals"]["avg_duration_ms_per_task"], 300.0)
        self.assertEqual([(t["task_id"], t["model"], t["tokens_out"]) for t in got["by_task"]],
                         [(one, "b", 30), (two, "", 30)])
        self.assertEqual((got["by_role"]["writer"]["count"], got["by_role"]["reviewer"]["cost_usd"]), (2, None))


class Runs(Case):
    """Workers are scripts that pop the next canned answer from a list and log each request."""

    def setUp(self):
        super().setUp()
        self.ln = self.line()
        self.charter(self.ln)
        self.log = self.tmp / "requests.jsonl"
        self.events = self.tmp / "events.jsonl"

    def worker(self, *answers):
        """Each answer is a Python expression over req and M (default metrics)."""
        script = self.tmp / "worker.py"
        script.write_text(
            "import json, os, sys, time\n"
            f"log = {str(self.log)!r}\n"
            "req = json.load(sys.stdin)\n"
            "turn = sum(1 for _ in open(log)) if os.path.exists(log) else 0\n"
            "open(log, 'a').write(json.dumps(req) + '\\n')\n"
            "M = {'tokens_out': 10, 'tokens_in': 1, 'cost_usd': 0.01, 'adapter': 'x', 'model': 'y'}\n"
            f"answer = eval({list(answers)!r}[turn])\n"
            "print(answer if isinstance(answer, str) else json.dumps(answer))\n"
        )
        self.log.unlink(missing_ok=True)
        return f"{PY} {shlex.quote(str(script))}"

    def run_line(self, *answers, extra=()):
        notify = f"{PY} {shlex.quote(str(REPO / 'examples' / 'mock_notify.py'))} {shlex.quote(str(self.events))}"
        return self.ok("run", self.ln, "--worker-cmd", self.worker(*answers), "--notify-cmd", notify,
                       "--allow-loopback", *extra)

    def requests(self):
        return [json.loads(row) for row in self.log.read_text().splitlines()]

    def sent(self):
        return [json.loads(row)["event"] for row in self.events.read_text().splitlines()]

    def answer(self, payload, **extra):
        return repr({"ok": True, "payload": payload, **extra})[:-1] + ", 'metrics': M}"

    GOAL = {"action": "follow_up", "rule_id": "goal", "source_report_id": None, "rationale": "r",
            "question": "Q?", "decision_for": "D"}

    def finish(self):
        return ("{'ok': True, 'metrics': M, 'payload': {'action': 'emit_report', 'rule_id': '', 'rationale': 'r',"
                " 'source_report_id': req['report']['report_id']}}")

    def test_full_run_with_revision(self):
        report = self.report(guess(load_bearing=True))
        out = self.run_line(
            self.answer(self.GOAL),
            self.answer(report, changed=False),
            self.answer(self.review(report, "not_supported")),
            self.answer(report),
            self.answer(self.review(report)),
            self.finish(),
        )
        self.assertEqual((out["stop_reason"], out["line_status"], out["steps_executed"]), ("finished", "closed", 6))
        self.assertEqual((out["rounds_completed"], out["notifications_sent"]), (1, 2))
        self.assertEqual(self.sent(), ["report_ready", "line_finished"])
        first, write, review, rewrite, _, decide = self.requests()
        self.assertEqual(
            list(first),
            ["role", "step", "line", "charter", "task", "sources", "report", "review", "retry_error"],
        )
        self.assertEqual((first["role"], first["task"], first["report"], first["review"]), ("planner", None, None, None))
        self.assertEqual((write["step"], write["report"], write["review"]), ("write", None, None))
        self.assertEqual((review["report"]["author"], review["report"]["changed"]), ("run:writer", False))
        self.assertEqual((rewrite["report"]["status"], rewrite["review"]["report_status"]), ("returned", "returned"))
        self.assertEqual((decide["report"]["status"], decide["review"]["reviewer"]), ("approved", "run:reviewer"))

    def test_second_return_fails_and_continue_gives_a_fresh_start(self):
        report = self.report(guess(load_bearing=True))
        cycle = [self.answer(report), self.answer(self.review(report, "not_supported"))]
        self.task(self.ln)
        out = self.run_line(*cycle, *cycle)
        self.assertEqual((out["stop_reason"], out["line_status"], out["steps_executed"]), ("worker_failed", "paused", 4))
        self.assertEqual(self.sent(), ["checkin_needed"])
        self.ok("checkin", "approve", out["checkin_id"], "--action", "continue")
        self.assertEqual(self.run_line(*cycle, *cycle)["steps_executed"], 4)

    def test_fetch_then_write(self):
        base = self.serve(a=FACT)
        self.task(self.ln)
        finding = {**sourced("SID"), "source_id": "SID"}
        write = self.answer(self.report(finding)).replace("'SID'", "req['sources'][0]['source_id']")
        ask = f"{{'ok': True, 'fetch_urls': ['{base}/a'], 'metrics': M}}"
        missing = f"{{'ok': True, 'fetch_urls': ['{base}/none'], 'metrics': M}}"
        out = self.run_line(missing, ask, ask, write, extra=["--max-steps", 4])
        self.assertEqual((out["stop_reason"], out["line_status"], out["checkin_id"]), ("max_steps", "open", None))
        requests = self.requests()
        self.assertIn("HTTP 404", requests[1]["retry_error"])
        self.assertIsNone(requests[2]["retry_error"])
        self.assertEqual(requests[2]["sources"][0]["text"], FACT)
        self.assertIn("already used", requests[3]["retry_error"])
        self.assertEqual(self.sql("SELECT status FROM reports"), [("submitted",)])

    def test_second_refusal_fails(self):
        self.task(self.ln)
        both = "{'ok': True, 'fetch_urls': ['http://x/'], 'payload': {}, 'metrics': M}"
        out = self.run_line(both, self.answer({}))
        self.assertEqual((out["stop_reason"], out["steps_executed"]), ("worker_failed", 2))

    def test_planner_retry(self):
        out = self.run_line(self.answer({**self.GOAL, "rule_id": "R1"}), self.answer(self.GOAL),
                            extra=["--max-steps", 2])
        self.assertEqual(out["stop_reason"], "max_steps")
        self.assertIn("approved report", self.requests()[1]["retry_error"])
        self.assertEqual(len(self.ok("task", "list")["tasks"]), 1)

    def test_broken_workers(self):
        answers = {
            "crash": "sys.exit(3)", "text": "'hello'", "not ok": "{'ok': False, 'error': 'tired', 'metrics': M}",
            "list": "[1]", "slow": "time.sleep(60)",
        }
        for name, answer in answers.items():
            with self.subTest(name):
                started = time.monotonic()
                out = self.run_line(answer, extra=["--worker-timeout", "1"] if name == "slow" else [])
                self.assertEqual((out["stop_reason"], out["line_status"]), ("worker_failed", "paused"))
                self.assertLess(time.monotonic() - started, 20)
                self.ok("checkin", "approve", out["checkin_id"], "--action", "continue")
        out = self.ok("run", self.ln, "--worker-cmd", "/no/such/program")
        self.assertEqual(out["stop_reason"], "worker_failed")
        outcomes = [row[0] for row in self.sql("SELECT outcome FROM metrics")]
        self.assertEqual(outcomes.count("timeout"), 1)

    def test_timeout_kills_grandchildren(self):
        marker = self.tmp / "survived"
        child = f"import time; time.sleep(2); open({str(marker)!r}, 'w')"
        answer = f"__import__('subprocess').run([sys.executable, '-c', {child!r}])"
        self.assertEqual(self.run_line(answer, extra=["--worker-timeout", "1"])["stop_reason"], "worker_failed")
        time.sleep(1.8)
        self.assertFalse(marker.exists())

    def test_missing_metrics_fail_closed_before_acting(self):
        for answer in (repr({"ok": True, "payload": self.GOAL}),
                       repr({"ok": True, "payload": self.GOAL, "metrics": {"tokens_out": "9"}})):
            out = self.run_line(answer)
            self.assertEqual((out["stop_reason"], out["line_status"]), ("limit_tokens", "paused"))
            self.assertEqual(self.ok("task", "list")["tasks"], [])
            self.ok("checkin", "approve", out["checkin_id"], "--action", "continue")

    def test_tampered_source_stops_the_run(self):
        base = self.serve(a=FACT)
        path = self.fetch(self.task(self.ln), f"{base}/a")["file_path"]
        Path(path).write_text("evil")
        out = self.run_line("{}")
        self.assertEqual((out["stop_reason"], out["steps_executed"]), ("worker_failed", 0))

    def test_preconditions_and_command_precedence(self):
        self.refused("run", self.ln, says="no command")
        self.refused("run", self.ln, "--writer-cmd", "x", "--planner-cmd", "x", says="reviewer")
        self.refused("run", self.ln, "--worker-cmd", "'unclosed")
        os.environ["CROSSCHECK_PLANNER_CMD"] = os.environ["CROSSCHECK_WORKER_CMD"] = "/no/such/program"
        good = self.worker(self.answer(self.GOAL))
        out = self.ok("run", self.ln, "--worker-cmd", good, "--max-steps", 1)
        self.assertEqual(out["stop_reason"], "max_steps")
        self.ok("charter", "pause", self.ln)
        self.refused("run", self.ln, "--worker-cmd", good, says="charter")
        self.ok("line", "close", self.ln)
        self.refused("run", self.ln, "--worker-cmd", good, says="not open")

    def test_line_closed_by_someone_else_mid_run(self):
        close = (
            "__import__('subprocess').run([sys.executable, '-m', 'crosscheck', '--root', "
            f"{str(self.root)!r}, 'line', 'close', req['line']['line_id']], cwd={str(REPO)!r}, "
            "stdout=__import__('subprocess').DEVNULL) and "
        )
        out = self.run_line(close + self.answer(self.GOAL), self.answer(self.GOAL))
        self.assertEqual((out["stop_reason"], out["line_status"], out["checkin_id"]), ("finished", "closed", None))


class Notifications(Case):
    def test_failures_are_logged_and_harmless(self):
        for command, status, exit_code in (
            (f"{PY} -c 'import sys; sys.exit(4)'", "failed", 4),
            ("/no/such/program", "failed", None),
            ("'unclosed", "failed", None),
            (f"{PY} -c 'import time; time.sleep(30)'", "timeout", None),
            (f"{PY} {shlex.quote(str(REPO / 'examples' / 'mock_notify.py'))}", "sent", 0),
        ):
            with self.subTest(command):
                line = self.line()
                self.charter(line)
                out = self.ok("tokens", "record", "--line", line, "--role", "writer",
                              "--notify-cmd", command, "--notify-timeout", "1" if status == "timeout" else "10")
                self.assertTrue(out["limit_tripped"])
                row = self.sql("SELECT status, exit_code, event FROM notifications ORDER BY seq DESC LIMIT 1")[0]
                self.assertEqual(row, (status, exit_code, "checkin_needed"))

    def test_payload(self):
        log = self.tmp / "log"
        os.environ["CROSSCHECK_NOTIFY_CMD"] = f"{PY} {shlex.quote(str(REPO / 'examples' / 'mock_notify.py'))} {log}"
        line = self.line()
        self.charter(line)
        out = self.ok("tokens", "record", "--line", line, "--role", "writer", "--now", "2026-12-01T00:00:00Z")
        event = json.loads(log.read_text())
        self.assertEqual(
            sorted(event),
            sorted(["event", "timestamp", "line_id", "task_id", "report_id", "parent_line_id", "title", "summary",
                    "recommended_action", "reply_cmd"]),
        )
        self.assertEqual((event["timestamp"], event["task_id"]), ("2026-12-01T00:00:00Z", None))
        self.assertIn(out["checkin_id"], event["reply_cmd"])


class DocsAndExamples(Case):
    def test_readme_walkthrough(self):
        page = (REPO / "examples" / "sample-source.txt").read_text()
        base = self.serve(page=page)
        line = self.line()
        self.ok("charter", "set", line, REPO / "examples" / "charter.json")
        self.ok("charter", "approve", line)
        worker = f"{PY} {shlex.quote(str(REPO / 'examples' / 'mock_worker.py'))}"
        out = self.ok("run", line, "--allow-loopback", "--worker-cmd", f"{worker} {base}/page")
        self.assertEqual(out["stop_reason"], "finished")
        self.assertIn("Cell temperature stayed below 41 degrees", Path(out["report_path"]).read_text())

    def test_shell_templates_parse(self):
        for path in sorted((REPO / "examples").glob("*.sh")):
            self.assertEqual(subprocess.run(["sh", "-n", path]).returncode, 0, path)

    def test_local_links_resolve(self):
        for page in (REPO / "README.md", *(REPO / "docs").glob("*.md")):
            for target in re.findall(r"\]\(([^)#]+)[^)]*\)", page.read_text()):
                self.assertTrue((page.parent / target).exists(), f"{page.name} links to missing {target}")

    def test_every_command_is_documented(self):
        text = (REPO / "docs" / "cli.md").read_text()
        from crosscheck.cli import build_parser

        def walk(parser, path=()):
            groups = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)]
            for group in groups:
                for name, child in group.choices.items():
                    yield from walk(child, (*path, name))
            if not groups:
                yield " ".join(path), parser

        for name, parser in walk(build_parser()):
            self.assertIn(f"`{name}", text)
            for action in parser._actions:
                for flag in action.option_strings:
                    if flag.startswith("--") and flag != "--help":
                        self.assertIn(flag, text, f"{name} {flag}")


if __name__ == "__main__":
    unittest.main()
