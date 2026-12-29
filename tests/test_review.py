import unittest

from _support import PipelineTestCase, derived, guess, sourced


class ReviewTests(PipelineTestCase):
    def status(self, task_id):
        shown = self.ok("task", "show", task_id)
        return shown["task"]["status"], [r["status"] for r in shown["reports"]]

    def refuse(self, task_id, body, reviewer="bob"):
        return self.refused("review", "submit", task_id, "--reviewer", reviewer,
                            self.write_json(body, "review.json"))

    def test_own_report_or_blank_reviewer_is_refused(self):
        task_id = self.task("Alice")
        self.submit(task_id, [guess("G")])
        for reviewer in ("alice", " ALICE ", "  "):
            with self.subTest(reviewer=reviewer):
                self.refuse(task_id, self.review_body({}), reviewer)

    def test_needs_a_submitted_report(self):
        task_id = self.task()
        self.assertIn("no submitted", self.refuse(task_id, self.review_body({})))
        self.refuse("task_x", self.review_body({}))
        self.submit(task_id, [guess("G")])
        self.review(task_id, {})
        self.assertIn("no submitted", self.refuse(task_id, self.review_body({})))

    def test_outcome_by_verdict(self):
        for load_bearing, verdict, status, escalate in (
            (True, "holds", "approved", False),
            (True, "overstated", "returned", False),
            (True, "not_supported", "returned", False),
            (True, "could_not_check", "approved", True),
            (False, "overstated", "approved", False),
            (False, "not_supported", "returned", False),
            (False, "could_not_check", "approved", False),
        ):
            with self.subTest(load_bearing=load_bearing, verdict=verdict):
                task_id = self.task()
                report_id = self.submit(task_id, [guess("G", load_bearing)])
                result = self.review(task_id, {"G": verdict})
                self.assertEqual(
                    (result["report_id"], result["report_status"], result["needs_escalation"]),
                    (report_id, status, escalate))
                self.assertEqual(result["checkin_id"] is not None, status == "approved")
                self.assertEqual(self.status(task_id),
                                 ("closed" if status == "approved" else "open", [status]))

    def test_returned_report_can_be_resubmitted_by_another_author(self):
        task_id = self.task()
        self.submit(task_id, [guess("G", True)])
        self.review(task_id, {"G": "overstated"})
        self.submit(task_id, [guess("G", True)])
        self.review(task_id, {"G": "holds"})
        self.assertEqual(self.status(task_id), ("closed", ["returned", "approved"]))

    def test_invalid_reviews(self):
        task_id = self.task()
        self.submit(task_id, [guess("G", True), guess("H")])
        good = self.review_body({"G": "holds"})
        check = good["checks"][0]
        for changes in (
            {"checks": []}, {"checks": None}, {"checks": ["G"]}, {"checks": [check, check]},
            {"checks": [check, {**check, "finding_id": "X"}]},
            {"checks": [{**check, "finding_id": "H"}]},
            {"checks": [{**check, "verdict": "fine"}]}, {"checks": [{**check, "verdict": []}]},
            {"checks": [{**check, "note": None}]},
            {"counter_search_note": " "}, {"counter_search_note": None}, {"overall_note": None},
            {"contradicts_reports": "x"}, {"contradicts_reports": None},
            {"contradicts_reports": ["report_x"]},
        ):
            with self.subTest(changes=changes):
                self.refuse(task_id, {**good, **changes})
        self.refuse(task_id, "[]")
        self.review(task_id, {"G": "holds"})

    def test_contradicted_report_must_be_approved_in_the_same_line(self):
        other_line = self.approved(line_id=self.new_line())
        pending_task = self.task()
        pending = self.submit(pending_task, [guess("G")])
        task_id = self.task()
        own = self.submit(task_id, [guess("G")])
        for report_id in (other_line, pending, own):
            self.refuse(task_id, self.review_body({}, contradicts_reports=[report_id]))
        self.review(pending_task, {})
        self.review(task_id, {}, contradicts_reports=[pending])

    def warnings(self, *paths, load_bearing=True):
        task_id = self.task()
        findings = [sourced(f"F{i}", self.source(task_id, path), load_bearing)
                    for i, path in enumerate(paths)]
        self.submit(task_id, [guess("G", True), *findings])
        return self.review(
            task_id, {"G": "holds", **{f["id"]: "holds" for f in findings}}
        )["single_source_warnings"]

    def test_single_source_warnings(self):
        self.assertEqual(self.warnings("/a"), ["F0"])
        self.assertEqual(self.warnings("/a", "/b"), [])
        self.assertEqual(self.warnings("/a", "/mirror"), ["F0", "F1"], "same content")
        self.assertEqual(self.warnings("/c", "/to-c"), ["F0", "F1"], "same final URL")
        self.assertEqual(self.warnings("/a", load_bearing=False), [])
        self.assertEqual(self.warnings(), [])

    def test_origins_join_transitively_across_the_line(self):
        self.addCleanup(self.routes.update, dict(self.routes))
        self.assertEqual(self.warnings("/b", "/d"), [])
        # Another task sees /b serving /d's bytes, linking both earlier copies.
        self.routes["/b"] = self.routes["/d"]
        self.source(self.task(), "/b")
        self.routes["/b"] = (200, {}, b"Third version. Solar output rose by 18 percent in Q3 2026")
        self.assertEqual(self.warnings("/b", "/d"), ["F0", "F1"])
        other = self.new_line()
        self.line_id = other
        self.assertEqual(self.warnings("/b", "/d"), [], "other lines do not link origins")

    def test_checkin_kind_follows_next_task(self):
        for next_task, kind in (("Ask a lab", "decision"), (" None Needed ", "info")):
            report_id = self.approved(next_task=next_task)
            checkin = self.ok("checkin", "list")["checkins"][-1]
            self.assertEqual(checkin["checkin_id"], self.last_review["checkin_id"])
            self.assertEqual(
                (checkin["kind"], checkin["status"], checkin["report_id"], checkin["line_id"]),
                (kind, "open", report_id, self.line_id))

    def test_only_an_active_charter_suppresses_the_checkin(self):
        self.sql("INSERT INTO charters (line_id, status, body_json) VALUES (?, 'active', '{}')",
                 self.line_id)
        self.approved()
        self.assertIsNone(self.last_review["checkin_id"])
        self.sql("UPDATE charters SET status = 'paused'")
        self.approved()
        self.assertIsNotNone(self.last_review["checkin_id"])

    def test_human_output_lists_plain_strings(self):
        task_id = self.task()
        self.submit(task_id, [sourced("F1", self.source(task_id)), derived("D", "F1")])
        path = self.write_json(self.review_body({"F1": "holds"}), "review.json")
        code, out, err = self.invoke("review", "submit", task_id, "--reviewer", "bob", path)
        self.assertEqual(code, 0, err)
        self.assertIn("single_source_warnings: 1\n  - F1\n", out)


if __name__ == "__main__":
    unittest.main()
