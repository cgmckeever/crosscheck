import unittest

from _support import PipelineTestCase


class MetricsTests(PipelineTestCase):
    def record(self, *extra, role="writer", line_id=None):
        return self.ok("tokens", "record", "--line", line_id or self.line_id, "--role", role,
                       *extra)

    def test_token_limit(self):
        self.charter()
        first = self.record("--tokens-out", "999")
        self.assertEqual((first["limit_tripped"], first["checkin_id"], first["line_status"],
                          first["output_tokens_since_checkin"]), (False, None, "open", 999))
        second = self.record("--tokens-out", "1")
        self.assertEqual((second["limit_tripped"], second["line_status"]), (True, "paused"))
        third = self.record("--tokens-out", "5")
        self.assertEqual((third["limit_tripped"], third["output_tokens_since_checkin"]),
                         (False, 1005), "a halted line does not open a second check-in")
        [checkin] = self.ok("checkin", "list")["checkins"]
        self.assertEqual((checkin["checkin_id"], checkin["kind"]),
                         (second["checkin_id"], "limit_tokens"))
        self.ok("checkin", "approve", checkin["checkin_id"], "--action", "continue")
        self.assertFalse(self.record("--tokens-out", "999")["limit_tripped"])

    def test_unknown_output_tokens_halt_only_chartered_lines(self):
        for extra in ((), ("--tokens-out", "null")):
            with self.subTest(extra=extra):
                self.line_id = self.new_line()
                self.assertFalse(self.record(*extra)["limit_tripped"])
                self.charter()
                self.assertTrue(self.record(*extra)["limit_tripped"])

    def test_invalid_arguments(self):
        other = self.task(line_id=self.new_line())
        self.refused("tokens", "record", "--line", self.line_id, "--role", "writer",
                     "--task", other)
        self.refused("tokens", "record", "--line", "line_x", "--role", "writer")
        for extra in (("--tokens-out=-1",), ("--cost-usd", "nan"), ("--duration-ms", "x"),
                      ("--notify-timeout", "0"), ("--tokens-in", "99999999999999999999")):
            with self.subTest(extra=extra):
                self.refused("tokens", "record", "--line", self.line_id, "--role", "writer",
                             *extra, code=2)

    def test_empty_totals(self):
        result = self.ok("metrics")
        self.assertEqual(result, {
            "scope": "all", "by_role": {}, "by_task": [], "totals": {
                "duration_ms": 0, "tokens_in": 0, "tokens_out": 0, "tokens_cached": 0,
                "cost_usd": None, "reports_approved": 0, "reports_returned": 0, "rounds": 0,
                "forks": 0, "avg_tokens_out_per_report": 0.0, "avg_duration_ms_per_task": 0.0}})
        self.refused("metrics", "--line", "line_x")

    def test_aggregation(self):
        self.approved()
        first, second = self.task(), self.task()
        self.record("--task", first, "--tokens-in", "10", "--tokens-out", "20", "--duration-ms",
                    "100", "--cost-usd", "0.5", "--adapter", "a", "--model", "m1")
        self.record("--task", first, "--tokens-cached", "3", "--duration-ms", "200",
                    "--adapter", "b", "--model", "m2", role="reviewer")
        self.record("--task", second, "--tokens-out", "30", "--duration-ms", "100")
        self.record("--tokens-out", "10", "--duration-ms", "1000", role="planner")
        self.record("--tokens-out", "7", line_id=self.new_line())
        result = self.ok("metrics", "--line", self.line_id)
        totals = result["totals"]
        self.assertEqual((result["scope"], totals["tokens_out"], totals["duration_ms"],
                          totals["cost_usd"], totals["avg_tokens_out_per_report"],
                          totals["avg_duration_ms_per_task"]),
                         (self.line_id, 60, 1400, 0.5, 60.0, 200.0))
        self.assertEqual(result["by_role"]["writer"], {
            "duration_ms": 200, "tokens_in": 10, "tokens_out": 50, "tokens_cached": 0,
            "cost_usd": 0.5, "count": 2})
        self.assertEqual({row["task_id"]: row for row in result["by_task"]}[first], {
            "task_id": first, "line_id": self.line_id, "duration_ms": 300, "tokens_in": 10,
            "tokens_out": 20, "tokens_cached": 3, "cost_usd": 0.5, "adapter": "b", "model": "m2"})
        self.assertEqual(len(result["by_task"]), 2)
        self.assertEqual(self.ok("metrics")["totals"]["tokens_out"], 67)

    def test_status(self):
        self.approved()
        self.task()
        self.charter()
        self.record("--tokens-out", "5")
        other = self.new_line()
        self.assertEqual(self.ok("status"), {
            "lines": [
                {"line_id": self.line_id, "title": "T", "status": "open",
                 "charter_status": "active", "open_tasks": 1, "rounds_since_checkin": 0,
                 "output_tokens_since_checkin": 5},
                {"line_id": other, "title": "T", "status": "open", "charter_status": None,
                 "open_tasks": 0, "rounds_since_checkin": 0, "output_tokens_since_checkin": 0},
            ], "open_checkins": 1, "active_schedules": 0})
        scoped = self.ok("status", "--line", other)
        self.assertEqual((len(scoped["lines"]), scoped["open_checkins"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
