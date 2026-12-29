import copy
import unittest
from pathlib import Path
from unittest import mock

from _support import DOC, QUOTE, CliTestCase, FixtureServer
from crosscheck.store import Store

DELETE = object()


class ReportTests(CliTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = FixtureServer({"/doc": (200, {}, DOC.encode())})
        cls.addClassCleanup(cls.server.close)

    def setUp(self):
        super().setUp()
        self.task_id = self.new_task()
        self.source = self.fetch(self.task_id)
        self.report = {
            "question": "Did solar output rise?",
            "answer": "Yes.",
            "findings": [
                {"id": "F1", "claim": "Rose 18%", "mark": "sourced", "load_bearing": True,
                 "source_id": self.source["source_id"], "read_date": "2026-12-29",
                 "quote": QUOTE},
                {"id": "F2", "claim": "Growth", "mark": "derived", "load_bearing": False,
                 "derived_from": ["F1"], "derivation": "18 > 0"},
                {"id": "F3", "claim": "Q4 too", "mark": "guess", "load_bearing": False},
            ],
            "confidence": "medium",
            "confidence_why": "One source",
            "not_found": ["Q4 forecast"],
            "next_task": "none needed",
        }

    def fetch(self, task_id):
        return self.ok("fetch", task_id, self.server.base + "/doc", "--allow-loopback")

    def submit(self, *extra):
        return self.ok("report", "submit", self.task_id, self.write_json(self.report), *extra)

    def refuse(self, report, *extra):
        return self.refused("report", "submit", self.task_id, self.write_json(report), *extra)

    def changed_finding(self, index, **changes):
        report = copy.deepcopy(self.report)
        for key, value in changes.items():
            if value is DELETE:
                del report["findings"][index][key]
            else:
                report["findings"][index][key] = value
        return report

    def set_report_status(self, status):
        with Store.open(self.root) as store, store.transaction():
            store.conn.execute("UPDATE reports SET status = ?", (status,))

    def test_valid_report(self):
        result = self.submit()
        self.assertEqual((result["author"], result["status"], result["changed"]),
                         ("alice", "submitted", True))
        text = Path(result["report_path"]).read_text(encoding="utf-8")
        for expected in (QUOTE, "Rose 18%", "Derived from F1", "Q4 forecast", "none needed"):
            self.assertIn(expected, text)
        del result["task_id"]
        self.assertEqual(self.ok("task", "show", self.task_id)["reports"], [result])

    def test_changed_flag(self):
        self.assertFalse(self.submit("--no-changed")["changed"])
        self.set_report_status("returned")
        self.assertTrue(self.submit("--changed")["changed"])

    def test_author_precedence(self):
        self.assertEqual(self.submit("--author", " bob ")["author"], "bob")
        self.set_report_status("returned")
        self.assertEqual(self.submit("--author", "  ")["author"], "alice")

    def test_missing_author_is_refused(self):
        for author in (None, "  "):
            self.task_id = self.new_task(author=author)
            self.report["findings"][0]["source_id"] = self.fetch(self.task_id)["source_id"]
            self.assertIn("author", self.refuse(self.report))
            self.assertIn("author", self.refuse(self.report, "--author", " "))
            self.submit("--author", "bob")

    def test_resubmission_only_after_return(self):
        self.submit()
        self.refuse(self.report)
        self.set_report_status("approved")
        self.refuse(self.report)
        self.set_report_status("returned")
        self.submit()

    def test_closed_line_or_task_is_refused(self):
        with Store.open(self.root) as store, store.transaction():
            store.conn.execute("UPDATE tasks SET status = 'closed'")
        self.refuse(self.report)
        self.refused("fetch", self.task_id, self.server.base + "/doc", "--allow-loopback")
        with Store.open(self.root) as store, store.transaction():
            store.conn.execute("UPDATE tasks SET status = 'open'")
        self.ok("line", "close", self.line_id)
        self.refuse(self.report)

    def test_quote_ignores_only_whitespace(self):
        self.report["findings"][0]["quote"] = (
            "  Quarterly energy   report:\n\n Solar\toutput rose by 18 percent ")
        self.submit()

    def test_bad_quotes(self):
        for quote in (
            "Solar output rose by 19 percent in Q3 2026", "solar output rose by 18 percent",
            "Solar output rose, by 18 percent", "Solar   rose", "           x",
            "Leaked key [REDACTED] should be redacted.", "nothing like it [TRUNCATED]", "", 5,
        ):
            with self.subTest(quote=quote):
                self.refuse(self.changed_finding(0, quote=quote))

    def test_shortest_allowed_quote(self):
        self.report = self.changed_finding(0, quote="Solar output")  # 12 characters
        self.submit()

    def test_modified_or_missing_saved_copy(self):
        path = Path(self.source["file_path"])
        path.write_bytes(path.read_bytes() + b" ")
        self.assertIn("modified", self.refuse(self.report))
        path.unlink()
        self.assertIn("missing", self.refuse(self.report))

    def test_source_from_another_task(self):
        other = self.ok("task", "create", "--line", self.line_id, "--question", "Q",
                        "--decision-for", "D")["task_id"]
        self.refuse(self.changed_finding(0, source_id=self.fetch(other)["source_id"]))
        self.refuse(self.changed_finding(0, source_id="nope"))

    def test_invalid_finding_fields(self):
        cases = [(0, key, DELETE) for key in
                 ("id", "claim", "mark", "load_bearing", "source_id", "read_date", "quote")]
        cases += [(1, "derived_from", DELETE), (1, "derivation", DELETE), (2, "load_bearing", DELETE)]
        cases += [
            (0, "read_date", "2026-02-30"), (0, "read_date", "20260201"),
            (0, "read_date", "2026-1-1"), (0, "load_bearing", 1), (0, "mark", "fact"),
            (0, "mark", ["sourced"]), (0, "id", " "), (1, "id", "F1"), (1, "derivation", " "),
            (1, "derived_from", []), (1, "derived_from", "F1"), (1, "derived_from", ["F9"]),
            (1, "derived_from", ["F2"]), (1, "derived_from", [1]),
        ]
        for index, key, value in cases:
            with self.subTest(index=index, key=key, value=value):
                self.refuse(self.changed_finding(index, **{key: value}))

    def test_circular_derivation(self):
        self.report["findings"].append(
            {"id": "F4", "claim": "c", "mark": "derived", "load_bearing": False,
             "derived_from": ["F2"], "derivation": "d"})
        self.report["findings"][1]["derived_from"] = ["F1", "F4"]
        self.assertIn("circular", self.refuse(self.report))

    def test_invalid_report_fields(self):
        cases = [(key, None) for key in self.report] + [
            ("question", " "), ("answer", 3), ("findings", []), ("findings", ["x"]),
            ("findings", {}), ("confidence", "certain"), ("not_found", "x"), ("not_found", [1]),
            ("next_task", ""),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                self.refuse({**self.report, key: value})
                self.refuse({k: v for k, v in self.report.items() if k != key})

    def test_unreadable_input(self):
        for text in ("{", "[]", "", "[" * 200000):
            self.refuse(text)
        self.refused("report", "submit", self.task_id, self.temp / "absent.json")
        self.refused("report", "submit", self.task_id, self.temp)

    def test_unrecognized_fields_are_not_stored(self):
        self.report["findings"][2]["quote"] = "invented quotation"
        path = Path(self.submit()["report_path"])
        self.assertNotIn("invented quotation", path.read_text())
        self.assertNotIn("invented quotation", str(self.snapshot()))

    def test_render_neutralizes_markup(self):
        self.report["answer"] = "ok\n# Forged\n<img src=x> ![a](http://x)"
        text = Path(self.submit()["report_path"]).read_text()
        self.assertNotIn("\n# Forged", text)
        self.assertNotIn("<img", text)
        self.assertNotIn("![a]", text)

    def test_failed_file_write_leaves_no_row(self):
        with mock.patch("crosscheck.commands.new_file", side_effect=OSError("disk full")):
            self.refuse(self.report)
        self.report["answer"] = "\ud800"  # cannot be encoded as UTF-8
        self.refuse(self.report)


if __name__ == "__main__":
    unittest.main()
