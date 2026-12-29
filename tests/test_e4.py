"""Unit tests for Epic 4: charters, decision engine, brakes, fork_line, multi-harness run, metrics, notify, and shell templates."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

from tests.helpers import REPO_ROOT, FixtureHTTPServer, make_temp_workspace, run_cli, run_cli_json, write_json


def _sample_charter(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "goal": "Evaluate vendor security posture",
        "in_scope": ["TLS", "SOC2"],
        "out_of_scope": ["Pricing"],
        "follow_up_rules": [
            {"id": "r_follow", "when": "gap remains", "action": "follow_up"},
            {"id": "r_fork", "when": "adjacent risk found", "action": "fork_line"},
            {"id": "r_emit", "when": "goal answered", "action": "emit_report"},
        ],
        "finished_when": "All in-scope questions have verified findings",
        "must_escalate": ["Active breach"],
        "max_rounds": 3,
        "max_open_questions": 2,
        "max_output_tokens": 1000,
    }
    base.update(overrides)
    return base


class TestEpic4(unittest.TestCase):
    def setUp(self) -> None:
        self._td, self.tmp, self.root = make_temp_workspace()
        run_cli_json(["init"], root=self.root)
        self.line_id = run_cli_json(
            ["line", "create", "--title", "Security Eval", "--goal", "Evaluate vendor security posture"],
            root=self.root,
        )["line_id"]

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_charter_approval_reset_and_open_question_cap(self) -> None:
        p1 = write_json(self.tmp, "c1.json", _sample_charter(max_rounds=5, max_open_questions=1))
        s1 = run_cli_json(["charter", "set", self.line_id, str(p1)], root=self.root)
        self.assertEqual(s1["status"], "pending_approval")
        self.assertFalse(s1["approval_reset"])

        a1 = run_cli_json(["charter", "approve", self.line_id], root=self.root)
        self.assertEqual(a1["status"], "active")

        # Tightening caps keeps status active (approval_reset=False)
        p2 = write_json(self.tmp, "c2.json", _sample_charter(max_rounds=3, max_open_questions=1, max_output_tokens=500))
        s2 = run_cli_json(["charter", "set", self.line_id, str(p2)], root=self.root)
        self.assertEqual(s2["status"], "active")
        self.assertFalse(s2["approval_reset"])

        # Widening cap resets to pending_approval (approval_reset=True)
        p3 = write_json(self.tmp, "c3.json", _sample_charter(max_rounds=4, max_open_questions=1, max_output_tokens=500))
        s3 = run_cli_json(["charter", "set", self.line_id, str(p3)], root=self.root)
        self.assertEqual(s3["status"], "pending_approval")
        self.assertTrue(s3["approval_reset"])

        run_cli_json(["charter", "approve", self.line_id], root=self.root)

        # max_open_questions=1 enforced on task create
        run_cli_json(
            ["task", "create", "--line", self.line_id, "--question", "Q1", "--decision-for", "D1"],
            root=self.root,
        )
        rc, out, err = run_cli(
            ["task", "create", "--line", self.line_id, "--question", "Q2", "--decision-for", "D2", "--json"],
            root=self.root,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("limit_open_questions", err)

    def test_tokens_record_fail_closed_and_resume(self) -> None:
        p = write_json(self.tmp, "c.json", _sample_charter(max_output_tokens=200))
        run_cli_json(["charter", "set", self.line_id, str(p)], root=self.root)
        run_cli_json(["charter", "approve", self.line_id], root=self.root)

        # Below cap
        r1 = run_cli_json(
            ["tokens", "record", "--line", self.line_id, "--role", "writer", "--tokens-out", "100"],
            root=self.root,
        )
        self.assertFalse(r1["limit_tripped"])
        self.assertEqual(r1["output_tokens_since_checkin"], 100)

        # Omitted/null tokens-out fails closed immediately
        r2 = run_cli_json(
            ["tokens", "record", "--line", self.line_id, "--role", "reviewer", "--tokens-out", "null"],
            root=self.root,
        )
        self.assertTrue(r2["limit_tripped"])
        self.assertEqual(r2["line_status"], "paused")
        self.assertIsNotNone(r2["checkin_id"])

        # Continue resets counters and re-opens line
        res = run_cli_json(
            ["checkin", "approve", r2["checkin_id"], "--action", "continue"],
            root=self.root,
        )
        self.assertEqual(res["line_status"], "open")
        ch = run_cli_json(["charter", "show", self.line_id], root=self.root)
        self.assertEqual(ch["output_tokens_since_checkin"], 0)

    def test_decide_brakes_fork_and_quiet_schedule_tie_in(self) -> None:
        p = write_json(self.tmp, "c.json", _sample_charter(max_rounds=1, max_output_tokens=500))
        run_cli_json(["charter", "set", self.line_id, str(p)], root=self.root)
        run_cli_json(["charter", "approve", self.line_id], root=self.root)

        # Initial follow_up with 0 approved reports using rule_id="goal", source_report_id=null
        d0 = write_json(
            self.tmp,
            "d0.json",
            {
                "action": "follow_up",
                "rule_id": "goal",
                "source_report_id": None,
                "rationale": "Start first question",
                "question": "Check TLS?",
                "decision_for": "Security",
            },
        )
        res0 = run_cli_json(["decide", self.line_id, str(d0)], root=self.root)
        t1 = res0["created_task_id"]
        self.assertIsNotNone(t1)

        # Submit --no-changed report & approve -> should NOT count a round!
        rep = write_json(
            self.tmp,
            "rep.json",
            {
                "question": "Check TLS?",
                "answer": "No change.",
                "findings": [{"id": "f1", "claim": "Unchanged", "mark": "guess", "load_bearing": True}],
                "confidence": "low",
                "confidence_why": "Quiet.",
                "not_found": [],
                "next_task": "none needed",
            },
        )
        rev = write_json(
            self.tmp,
            "rev.json",
            {
                "checks": [{"finding_id": "f1", "verdict": "holds", "note": "ok"}],
                "counter_search_note": "Checked.",
                "overall_note": "",
            },
        )
        rep1_id = run_cli_json(
            ["report", "submit", t1, str(rep), "--author", "w", "--no-changed"],
            root=self.root,
        )["report_id"]
        run_cli_json(["review", "submit", t1, "--reviewer", "r", str(rev)], root=self.root)

        # Decide referencing quiet report creates t2 without tripping max_rounds=1!
        d1 = write_json(
            self.tmp,
            "d1.json",
            {
                "action": "follow_up",
                "rule_id": "r_follow",
                "source_report_id": rep1_id,
                "rationale": "Quiet check didn't consume a round.",
                "found_new": False,
                "question": "Check SOC2?",
                "decision_for": "Security",
            },
        )
        res1 = run_cli_json(["decide", self.line_id, str(d1)], root=self.root)
        self.assertIsNone(res1["stop_reason"])
        t2 = res1["created_task_id"]

        # Changed report on t2 -> decide trips limit_rounds (max_rounds=1) cleanly with zero orphaned tasks!
        rep2_id = run_cli_json(
            ["report", "submit", t2, str(rep), "--author", "w", "--changed"],
            root=self.root,
        )["report_id"]
        run_cli_json(["review", "submit", t2, "--reviewer", "r", str(rev)], root=self.root)

        d2 = write_json(
            self.tmp,
            "d2.json",
            {
                "action": "follow_up",
                "rule_id": "r_follow",
                "source_report_id": rep2_id,
                "rationale": "Dig deeper.",
                "found_new": True,
                "question": "Check ISO?",
                "decision_for": "Security",
            },
        )
        res2 = run_cli_json(["decide", self.line_id, str(d2)], root=self.root)
        self.assertEqual(res2["stop_reason"], "limit_rounds")
        self.assertIsNone(res2["created_task_id"])
        self.assertEqual(res2["line_status"], "paused")

        # Continue check-in -> re-running decide with same rep2_id must NOT double-count round!
        run_cli_json(["checkin", "approve", res2["checkin_id"], "--action", "continue"], root=self.root)
        d_fork = write_json(
            self.tmp,
            "d_fork.json",
            {
                "action": "fork_line",
                "rule_id": "r_fork",
                "source_report_id": rep2_id,
                "rationale": "Spawn child investigation.",
                "fork_title": "Child Risk",
                "fork_goal": "Check adjacent risk",
                "parent_finding_id": "f1",
            },
        )
        res_fork = run_cli_json(["decide", self.line_id, str(d_fork)], root=self.root)
        self.assertEqual(res_fork["stop_reason"], "forked")
        self.assertEqual(res_fork["fork_status"], "pending_approval")
        self.assertEqual(res_fork["line_status"], "open")

        # Approve fork check-in -> child line moves pending_approval -> open
        chk_fork = run_cli_json(
            ["checkin", "approve", res_fork["checkin_id"], "--action", "approve"],
            root=self.root,
        )
        self.assertEqual(chk_fork["line_status"], "open")

    def test_autonomous_run_happy_path_notify_metrics_and_shell_scripts(self) -> None:
        p = write_json(self.tmp, "c_run.json", _sample_charter(max_rounds=3, max_output_tokens=2000))
        run_cli_json(["charter", "set", self.line_id, str(p)], root=self.root)
        run_cli_json(["charter", "approve", self.line_id], root=self.root)

        notify_log = self.tmp / "notifications.jsonl"
        routes = {
            "/evidence": (
                200,
                {"Content-Type": "text/plain"},
                b"Security report confirms SOC2 Type II and TLS 1.3 are fully enforced.",
            )
        }
        with FixtureHTTPServer(routes) as srv:
            res = run_cli_json(
                [
                    "run",
                    self.line_id,
                    "--worker-cmd",
                    f"{sys.executable} {REPO_ROOT / 'examples' / 'mock_worker.py'}",
                    "--notify-cmd",
                    f"{sys.executable} {REPO_ROOT / 'examples' / 'mock_notify.py'}",
                    "--allow-loopback",
                ],
                root=self.root,
                env={
                    "MOCK_FETCH_URL": f"{srv.base_url}/evidence",
                    "CROSSCHECK_NOTIFY_LOG": str(notify_log),
                },
            )

        self.assertEqual(res["stop_reason"], "finished")
        self.assertEqual(res["line_status"], "closed")
        self.assertEqual(res["rounds_completed"], 1)
        self.assertEqual(res["notifications_sent"], 2)
        self.assertIsNotNone(res["report_path"])
        md_path = Path(res["report_path"])
        json_path = md_path.with_suffix(".json")
        self.assertTrue(md_path.is_file())
        self.assertTrue(json_path.is_file())

        brief = json.loads(json_path.read_text(encoding="utf-8"))
        for key in ("line_id", "title", "findings", "sources", "unknowns", "forked_lines", "metrics"):
            self.assertIn(key, brief)

        events = [json.loads(line)["event"] for line in notify_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(events, ["report_ready", "line_finished"])

        # Metrics & status check
        met = run_cli_json(["metrics", "--line", self.line_id], root=self.root)
        self.assertEqual(met["scope"], self.line_id)
        self.assertEqual(met["totals"]["reports_approved"], 1)
        self.assertEqual(met["totals"]["rounds"], 1)
        self.assertGreater(met["totals"]["tokens_out"], 0)
        self.assertIn("writer", met["by_role"])
        self.assertIn("reviewer", met["by_role"])
        self.assertIn("planner", met["by_role"])
        self.assertEqual(len(met["by_task"]), 1)

        st = run_cli_json(["status", "--line", self.line_id], root=self.root)
        self.assertEqual(st["lines"][0]["status"], "closed")

        # Verify notifications logged in SQLite
        conn = sqlite3.connect(str(self.root / "crosscheck.db"))
        try:
            n_rows = conn.execute("SELECT event, status FROM notifications ORDER BY seq ASC").fetchall()
            self.assertEqual(n_rows, [("report_ready", "sent"), ("line_finished", "sent")])
        finally:
            conn.close()

        # Verify example shell templates pass sh -n
        for sh_file in ("claude-worker.sh", "notify-slack.sh", "notify-twilio.sh"):
            proc = subprocess.run(
                ["sh", "-n", str(REPO_ROOT / "examples" / sh_file)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"{sh_file} failed sh -n: {proc.stderr}")

    def test_run_worker_timeout_and_missing_metrics_fail_closed(self) -> None:
        # Case 1: Worker timeout -> worker_failed + process killed
        p = write_json(self.tmp, "c_t.json", _sample_charter(max_rounds=2, max_output_tokens=1000))
        run_cli_json(["charter", "set", self.line_id, str(p)], root=self.root)
        run_cli_json(["charter", "approve", self.line_id], root=self.root)

        slow_worker = self.tmp / "slow_worker.py"
        slow_worker.write_text("import time; time.sleep(5)\n", encoding="utf-8")

        res_to = run_cli_json(
            [
                "run",
                self.line_id,
                "--worker-cmd",
                f"{sys.executable} {slow_worker}",
                "--worker-timeout",
                "0.3",
                "--notify-cmd",
                "false",
            ],
            root=self.root,
        )
        self.assertEqual(res_to["stop_reason"], "worker_failed")
        self.assertEqual(res_to["line_status"], "paused")
        self.assertEqual(res_to["notifications_sent"], 0)
        self.assertIsNotNone(res_to["checkin_id"])

        # Continue and test missing metrics fail-closed -> limit_tokens
        run_cli_json(["checkin", "approve", res_to["checkin_id"], "--action", "continue"], root=self.root)
        no_metrics_worker = self.tmp / "no_metrics.py"
        no_metrics_worker.write_text(
            "import json, sys; sys.stdin.read(); "
            "print(json.dumps({'ok': True, 'payload': {'action': 'stop', 'rule_id': 'goal', 'source_report_id': None, 'rationale': 'x', 'reason': 'y'}}))\n",
            encoding="utf-8",
        )
        res_nm = run_cli_json(
            ["run", self.line_id, "--worker-cmd", f"{sys.executable} {no_metrics_worker}"],
            root=self.root,
        )
        self.assertEqual(res_nm["stop_reason"], "limit_tokens")
        self.assertEqual(res_nm["line_status"], "paused")


if __name__ == "__main__":
    unittest.main()
