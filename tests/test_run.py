import json
import os
import shlex
import sys
import time
import unittest
from unittest import mock

from _support import QUOTE, PipelineTestCase, guess

# Answers every step correctly. A test's own code runs last and can change `out`;
# `n` counts all calls and `nth` the calls for this step, both from 1.
WORKER = '''
import json, os, sys, time
req = json.load(sys.stdin)
with open(LOG, "a") as f:
    f.write(json.dumps(req) + "\\n")
calls = [json.loads(line)["step"] for line in open(LOG)]
n, step = len(calls), req["step"]
nth = calls.count(step)
def report(**changes):
    source = req["sources"][-1] if req["sources"] else None
    finding = {"id": "F1", "claim": "C", "mark": "guess", "load_bearing": True}
    if source:
        finding |= {"mark": "sourced", "source_id": source["source_id"],
                    "read_date": "2026-12-29", "quote": QUOTE}
    return {"question": "Q", "answer": "A", "findings": [finding], "confidence": "low",
            "confidence_why": "W", "not_found": [], "next_task": "more", **changes}
def review(verdict="holds"):
    return {"checks": [{"finding_id": "F1", "verdict": verdict, "note": ""}],
            "counter_search_note": "N", "overall_note": ""}
def decision(action, **changes):
    rid = req["report"] and req["report"]["report_id"]
    return {"action": action, "rule_id": "R1" if rid else "goal", "source_report_id": rid,
            "rationale": "Y", **changes}
def follow_up(**changes):
    return decision("follow_up", question="Q", decision_for="D", **changes)
metrics = {"tokens_in": 1, "tokens_out": 10, "adapter": "mock", "model": "m"}
if step == "write":
    out = {"payload": report()}
elif step == "review":
    out = {"payload": review()}
else:
    out = {"payload": decision("emit_report") if req["report"] else follow_up()}
out = {"ok": True, "metrics": metrics, **out}
'''


class RunTests(PipelineTestCase):
    def setUp(self):
        super().setUp()
        self.log = self.temp / "requests.jsonl"
        self.charter()

    def worker(self, code="", name="worker.py"):
        path = self.temp / name
        path.write_text(f"LOG = {str(self.log)!r}\nQUOTE = {QUOTE!r}\nBASE = {self.server.base!r}\n"
                        f"{WORKER}\n{code}\nprint(json.dumps(out))\n")
        return shlex.join([sys.executable, str(path)])

    def run_line(self, code="", *extra):
        return self.ok("run", self.line_id, "--worker-cmd", self.worker(code),
                       "--allow-loopback", *extra)

    def requests(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def steps(self):
        return [request["step"] for request in self.requests()]

    def assert_failed(self, result, steps, text=""):
        self.assertEqual((result["stop_reason"], result["line_status"], result["steps_executed"]),
                         ("worker_failed", "paused", steps))
        [checkin] = self.ok("checkin", "list", "--status", "open")["checkins"]
        self.assertEqual((checkin["checkin_id"], checkin["kind"]),
                         (result["checkin_id"], "worker_failed"))
        self.assertIn(text, checkin["summary"])
        self.assertEqual(len(self.sql("SELECT * FROM metrics")), steps, "every call is recorded")

    # The normal path

    def test_from_goal_to_brief(self):
        result = self.run_line('if step == "write" and not req["sources"]:\n'
                               '    out = {"ok": True, "metrics": metrics,'
                               ' "fetch_urls": [BASE + "/a", BASE + "/b"]}')
        self.assertEqual({k: v for k, v in result.items() if k != "report_path"}, {
            "line_id": self.line_id, "line_status": "closed", "rounds_completed": 1,
            "steps_executed": 5, "stop_reason": "finished", "checkin_id": None,
            "forked_lines": [], "notifications_sent": 0})
        self.assertTrue(os.path.isfile(result["report_path"]))
        self.assertEqual(self.steps(), ["decide", "write", "write", "review", "decide"])
        first, _, second, review, last = self.requests()
        self.assertEqual((first["task"], first["report"], first["review"], first["sources"]),
                         (None, None, None, []))
        self.assertEqual(set(first), {"role", "step", "line", "charter", "task", "sources",
                                      "report", "review", "retry_error"})
        self.assertEqual([s["url"][-2:] for s in second["sources"]], ["/a", "/b"])
        self.assertEqual(set(second["sources"][0]), {
            "source_id", "url", "final_url", "sha256", "truncated", "redactions_count", "text"})
        self.assertIn("[REDACTED]", second["sources"][0]["text"])
        self.assertEqual((review["report"]["author"], review["report"]["status"]),
                         ("run:writer", "submitted"))
        self.assertEqual((last["review"]["reviewer"], last["report"]["status"]),
                         ("run:reviewer", "approved"))
        by_role = self.ok("metrics")["by_role"]
        self.assertEqual({role: row["count"] for role, row in by_role.items()},
                         {"planner": 2, "writer": 2, "reviewer": 1})

    def test_max_steps_then_resume(self):
        for expected in ("decide", "write", "review"):
            result = self.run_line("", "--max-steps", "1")
            self.assertEqual((result["stop_reason"], result["line_status"], result["checkin_id"],
                              result["steps_executed"]), ("max_steps", "open", None, 1))
            self.assertEqual(self.steps()[-1], expected)
        self.assertEqual(self.run_line("", "--max-steps", "1")["stop_reason"], "finished")

    def test_submitted_reports_are_reviewed_before_older_tasks_are_written(self):
        self.task()
        self.submit(self.task(), [{**guess("F1"), "load_bearing": True}])
        self.run_line("", "--max-steps", "2")
        self.assertEqual(self.steps(), ["review", "write"])

    def test_round_limit_leaves_no_open_task(self):
        self.charter(max_rounds=2)
        result = self.run_line('if step == "decide": out["payload"] = follow_up()')
        self.assertEqual((result["stop_reason"], result["rounds_completed"]), ("limit_rounds", 2))
        self.assertEqual({t["status"] for t in self.ok("task", "list")["tasks"]}, {"closed"})

    def test_quiet_reports_are_not_rounds(self):
        result = self.run_line('if step == "write": out["changed"] = False')
        self.assertEqual((result["stop_reason"], result["rounds_completed"]), ("finished", 0))

    def test_fork_halts_the_run(self):
        result = self.run_line(
            'if req["report"] and step == "decide": out["payload"] = decision('
            '"fork_line", rule_id="R2", fork_title="T", fork_goal="G")')
        self.assertEqual((result["stop_reason"], result["line_status"]), ("forked", "open"))
        self.assertEqual(result["forked_lines"],
                         [self.ok("line", "list")["lines"][-1]["line_id"]])

    # Commands

    def test_preconditions_and_configuration(self):
        for command in (None, "'unbalanced"):
            extra = ["--worker-cmd", command] if command else ["--writer-cmd", "true"]
            self.refused("run", self.line_id, *extra)
        self.ok("charter", "pause", self.line_id)
        self.refused("run", self.line_id, "--worker-cmd", "true")
        self.ok("charter", "approve", self.line_id)
        self.ok("line", "close", self.line_id)
        self.refused("run", self.line_id, "--worker-cmd", "true")

    def test_command_precedence(self):
        from crosscheck.runner import resolve_commands

        none = dict.fromkeys(("writer", "reviewer", "planner"))
        env = {"CROSSCHECK_WRITER_CMD": "env-writer", "CROSSCHECK_WORKER_CMD": "env-worker x"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(resolve_commands(none, None), {
                "writer": ["env-writer"], "reviewer": ["env-worker", "x"],
                "planner": ["env-worker", "x"]})
            self.assertEqual(resolve_commands({**none, "planner": "flag"}, "worker"), {
                "writer": ["worker"], "reviewer": ["worker"], "planner": ["flag"]})

    # Retries and failures

    def test_a_refused_step_is_retried_once_with_the_reason(self):
        for step, bad, reason in (
            ("write", 'report(answer="")', "answer"), ("review", '{"checks": []}', "F1"),
            ("decide", 'follow_up(rule_id="nope")', "goal"),
        ):
            with self.subTest(step=step):
                self.line_id = self.new_line()
                self.charter()
                self.log.unlink(missing_ok=True)
                code = f'if step == {step!r} and nth == 1: out["payload"] = {bad}'
                self.assertEqual(self.run_line(code)["stop_reason"], "finished")
                errors = [r["retry_error"] for r in self.requests() if r["step"] == step]
                self.assertIsNone(errors[0])
                self.assertIn(reason, errors[1])

    def test_a_second_refusal_fails(self):
        self.assert_failed(self.run_line('if step == "write": out["payload"] = {}'), 3, "refused")

    def test_unusable_output_fails_at_once(self):
        for code, text in (
            ("sys.stderr.write('boom sk-ant-secretvalue12345'); sys.exit(3)",
             "exited with code 3. boom [REDACTED]"),
            ("print('nonsense')", "not usable JSON"),
            ("out = []", "not usable JSON"),
            ("out['ok'] = False", "ok: true"),
            ("out['metrics'] = {'tokens_out': -1}", "tokens_out"),
        ):
            with self.subTest(code=code):
                self.sql("DELETE FROM metrics")
                self.line_id = self.new_line()
                self.charter()
                result = self.run_line(code)
                self.assert_failed(result, 1, text)
                self.ok("checkin", "approve", result["checkin_id"], "--action", "drop")

    def test_missing_program_fails(self):
        result = self.ok("run", self.line_id, "--worker-cmd", "/no/such/program")
        self.assert_failed(result, 1, "could not start")

    def test_text_that_cannot_be_stored_fails_cleanly(self):
        result = self.run_line('if step == "decide": out["payload"] = follow_up('
                               'rule_id="\\ud800")')
        self.assert_failed(result, 2)

    def test_timeout_kills_the_whole_process_group(self):
        marker = self.temp / "survived"
        command = f"/bin/sh -c '(sleep 1; touch {marker}) & wait'"
        result = self.ok("run", self.line_id, "--worker-cmd", command, "--worker-timeout", "0.2")
        self.assert_failed(result, 1, "longer than 0.2 seconds")
        self.assertEqual(self.sql("SELECT outcome FROM metrics"), [{"outcome": "timeout"}])
        time.sleep(1.2)
        self.assertFalse(marker.exists())

    def test_a_returned_report_is_revised_once(self):
        result = self.run_line('if step == "review" and nth == 1:'
                               ' out["payload"] = review("not_supported")')
        self.assertEqual(result["stop_reason"], "finished")
        revision = [r for r in self.requests() if r["step"] == "write"][1]
        self.assertEqual((revision["report"]["status"], revision["review"]["report_status"]),
                         ("returned", "returned"))
        self.assertEqual(self.ok("metrics")["totals"]["reports_returned"], 1)

    def test_a_second_return_fails_even_across_runs(self):
        code = 'if step == "review": out["payload"] = review("not_supported")'
        self.assertEqual(self.run_line(code, "--max-steps", "3")["stop_reason"], "max_steps")
        self.sql("DELETE FROM metrics")
        self.assert_failed(self.run_line(code), 2, "returned 2 reports")

    def test_fetch_failures(self):
        ask = ('if step == "write" and not req["sources"]: out = {"ok": True, "metrics": metrics,'
               ' "fetch_urls": [BASE + ("/a" if nth > %d else "/missing")]}')
        self.assertEqual(self.run_line(ask % 1)["stop_reason"], "finished")
        self.assertIn("404", self.requests()[2]["retry_error"])
        self.line_id = self.new_line()
        self.charter()
        self.sql("DELETE FROM metrics")
        self.log.unlink()
        self.assert_failed(self.run_line(ask % 9), 3, "404")

    def test_loopback_needs_the_flag(self):
        command = self.worker('if step == "write": out = {"ok": True, "metrics": metrics,'
                              ' "fetch_urls": [BASE + "/a"]}')
        self.assert_failed(self.ok("run", self.line_id, "--worker-cmd", command), 3,
                           "blocked_address")

    def test_sources_are_fetched_only_once_per_revision(self):
        result = self.run_line('if step == "write": out = {"ok": True, "metrics": metrics,'
                               ' "fetch_urls": [BASE + "/a"]}')
        self.assert_failed(result, 4, "already fetched")

    def test_fetch_and_payload_together_are_refused(self):
        self.assert_failed(
            self.run_line('if step == "write": out["fetch_urls"] = [BASE + "/a"]'), 3, "not both")
        self.assertEqual(self.sql("SELECT * FROM sources"), [])

    # Token limit

    def test_missing_metrics_fail_closed(self):
        for step, tasks, reports in (("decide", 0, 0), ("write", 1, 1)):
            with self.subTest(step=step):
                self.line_id = self.new_line()
                self.charter()
                result = self.run_line(f'if step == {step!r}: del out["metrics"]')
                self.assertEqual((result["stop_reason"], result["line_status"]),
                                 ("limit_tokens", "paused"))
                self.assertIsNotNone(result["checkin_id"])
                listed = self.ok("task", "list", "--line", self.line_id)["tasks"]
                self.assertEqual(len(listed), tasks)
                self.assertEqual(sum(len(self.ok("task", "show", t["task_id"])["reports"])
                                     for t in listed), reports)

    def test_continuing_after_the_token_limit_keeps_finished_work(self):
        self.charter(max_output_tokens=20)
        result = self.run_line()
        self.assertEqual((result["stop_reason"], self.steps()),
                         ("limit_tokens", ["decide", "write"]))
        self.ok("checkin", "approve", result["checkin_id"], "--action", "continue")
        self.run_line("", "--max-steps", "1")
        self.assertEqual(self.steps()[-1], "review")

    # Outside influence

    def test_pausing_the_charter_during_a_run_stops_it(self):
        pause = ('if step == "write":\n    import subprocess\n    subprocess.run([sys.executable,'
                 f' "-m", "crosscheck", "charter", "pause", {self.line_id!r}], check=True,'
                 ' stdout=subprocess.DEVNULL)')
        result = self.run_line(pause)
        self.assertEqual((result["stop_reason"], result["line_status"], result["checkin_id"],
                          result["steps_executed"]), ("stopped", "open", None, 2))

    def test_modified_sources_are_withheld(self):
        task_id = self.task()
        source_id = self.source(task_id)
        (self.root / "sources" / f"{source_id}.txt").write_text("tampered")
        self.run_line("", "--max-steps", "1")
        self.assertEqual(self.requests()[0]["sources"], [])

    def test_notifications(self):
        out = self.temp / "events.jsonl"
        script = self.temp / "notify.py"
        script.write_text(f"import sys\nopen({str(out)!r}, 'a').write(sys.stdin.read() + '\\n')\n")
        result = self.run_line("", "--notify-cmd", shlex.join([sys.executable, str(script)]))
        self.assertEqual(result["notifications_sent"], 2)
        self.assertEqual([json.loads(line)["event"] for line in out.read_text().splitlines()],
                         ["report_ready", "line_finished"])


if __name__ == "__main__":
    unittest.main()
