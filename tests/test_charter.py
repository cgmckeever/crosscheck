import unittest

from _support import CHARTER, PipelineTestCase


class CharterTests(PipelineTestCase):
    def set(self, **changes):
        path = self.write_json({**CHARTER, **changes}, "charter.json")
        return self.ok("charter", "set", self.line_id, path)

    def test_lifecycle(self):
        self.refused("charter", "show", self.line_id)
        self.refused("charter", "approve", self.line_id)
        self.assertEqual(self.set(), {"line_id": self.line_id, "status": "pending_approval",
                                      "approval_reset": False})
        self.refused("charter", "pause", self.line_id)
        self.assertEqual(self.ok("charter", "approve", self.line_id),
                         {"line_id": self.line_id, "status": "active"})
        self.refused("charter", "approve", self.line_id)
        self.assertEqual(self.ok("charter", "pause", self.line_id)["status"], "paused")
        self.assertEqual(self.ok("charter", "show", self.line_id), {
            "line_id": self.line_id, "status": "paused", "charter": CHARTER,
            "rounds_since_checkin": 0, "output_tokens_since_checkin": 0,
            "empty_rounds_streak": 0})
        self.ok("charter", "approve", self.line_id)
        self.refused("charter", "set", "line_x", self.temp / "charter.json")

    def test_only_tightening_keeps_an_active_charter_approved(self):
        rule = CHARTER["follow_up_rules"][0]
        for changes, keeps in (
            ({}, True),
            ({"max_rounds": 4}, True),
            ({"max_rounds": 1, "max_open_questions": 1, "max_output_tokens": 1}, True),
            ({"max_rounds": 6}, False),
            ({"max_rounds": 4, "max_output_tokens": 1001}, False),
            ({"max_rounds": 4, "goal": "Other"}, False),
            ({"must_escalate": ["x"]}, False),
            ({"follow_up_rules": [rule]}, False),
        ):
            with self.subTest(changes=changes):
                self.set()
                if self.ok("charter", "show", self.line_id)["status"] != "active":
                    self.ok("charter", "approve", self.line_id)
                result = self.set(**changes)
                self.assertEqual((result["status"], result["approval_reset"]),
                                 ("active", False) if keeps else ("pending_approval", True))

    def test_changing_a_paused_charter_needs_approval(self):
        self.charter()
        self.ok("charter", "pause", self.line_id)
        result = self.set(max_rounds=1)
        self.assertEqual((result["status"], result["approval_reset"]),
                         ("pending_approval", False))

    def test_default_caps(self):
        body = {k: v for k, v in CHARTER.items() if k not in ("max_rounds", "max_open_questions")}
        self.ok("charter", "set", self.line_id, self.write_json(body))
        shown = self.ok("charter", "show", self.line_id)["charter"]
        self.assertEqual((shown["max_rounds"], shown["max_open_questions"]), (5, 3))

    def test_invalid_charters(self):
        rule = CHARTER["follow_up_rules"][0]
        for changes in (
            {"goal": ""}, {"in_scope": "x"}, {"out_of_scope": [1]}, {"finished_when": None},
            {"must_escalate": None}, {"follow_up_rules": []}, {"follow_up_rules": [rule, rule]},
            {"follow_up_rules": [{**rule, "action": "dance"}]},
            {"follow_up_rules": [{**rule, "when": ""}]},
            {"max_rounds": 0}, {"max_rounds": True}, {"max_rounds": None},
            {"max_open_questions": 1.5}, {"max_output_tokens": None},
        ):
            with self.subTest(changes=changes):
                path = self.write_json({**CHARTER, **changes})
                self.refused("charter", "set", self.line_id, path)

    def test_open_question_cap_applies_while_active(self):
        self.charter(max_open_questions=1)
        self.task()
        args = ("task", "create", "--line", self.line_id, "--question", "Q", "--decision-for", "D")
        self.assertIn("limit_open_questions", self.refused(*args))
        self.ok("charter", "pause", self.line_id)
        self.ok(*args)


if __name__ == "__main__":
    unittest.main()
