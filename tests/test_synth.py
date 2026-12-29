import unittest

from _support import PipelineTestCase, derived, guess, sourced


def ref(report_id, finding_id):
    return {"report_id": report_id, "finding_id": finding_id}


def agreement(item_id, mark, *refs):
    return {"id": item_id, "claim": "C", "mark": mark, "refs": list(refs)}


class SynthTests(PipelineTestCase):
    @staticmethod
    def body(*agreements, **changes):
        return {"agreements": agreements, "contradictions": [], "unknowns": [],
                "next_task": "none needed", **changes}

    def synth(self, *agreements, author="eve", **changes):
        path = self.write_json(self.body(*agreements, **changes), "synth.json")
        return self.ok("synth", "submit", self.line_id, "--author", author, path)

    def refuse(self, *agreements, line_id=None, author="eve", **changes):
        path = self.write_json(self.body(*agreements, **changes), "synth.json")
        return self.refused("synth", "submit", line_id or self.line_id, "--author", author, path)

    def sourced_report(self, path="/a", author="alice", **changes):
        task_id = self.task(author)
        report_id = self.submit(task_id, [sourced("F", self.source(task_id, path))])
        self.review(task_id, {"F": "holds"}, **changes)
        return report_id

    def test_mark_cannot_exceed_the_weakest_ref(self):
        task_id = self.task()
        findings = [
            sourced("S", self.source(task_id)), guess("G"), derived("D", "S"),
            derived("DD", "D"), derived("L", "S", "G"), derived("LL", "L", "D"),
        ]
        report_id = self.submit(task_id, findings)
        self.review(task_id, {f["id"]: "holds" for f in findings})
        marks = ("guess", "derived", "sourced")
        for refs, strongest in (
            (["S"], 2), (["D"], 1), (["DD"], 1), (["G"], 0), (["L"], 0), (["LL"], 0),
            (["S", "S"], 2), (["S", "D"], 1), (["S", "G"], 0), (["G", "G", "G"], 0),
        ):
            for strength, mark in enumerate(marks):
                item = agreement("A", mark, *(ref(report_id, f) for f in refs))
                with self.subTest(refs=refs, mark=mark):
                    if strength <= strongest:
                        self.synth(item)
                    else:
                        self.assertIn(f"only support {marks[strongest]}", self.refuse(item))

    def test_refs_must_be_approved_findings_that_hold(self):
        task_id = self.task()
        findings = [guess(x) for x in ("holds", "overstated", "could_not_check", "unchecked")]
        report_id = self.submit(task_id, findings)
        first = agreement("A", "guess", ref(report_id, "holds"))
        self.assertIn("not an approved report", self.refuse(first))
        self.review(task_id, {f["id"]: f["id"] for f in findings[:3]})

        returned_task = self.task()
        returned = self.submit(returned_task, [guess("G"), guess("H")])
        self.review(returned_task, {"G": "holds", "H": "not_supported"})
        foreign = self.approved(line_id=self.new_line())
        for bad in (ref(report_id, "overstated"), ref(report_id, "could_not_check"),
                    ref(report_id, "unchecked"), ref(report_id, "missing"),
                    ref(returned, "G"), ref(foreign, "G"), ref("report_x", "G")):
            with self.subTest(ref=bad):
                self.refuse(agreement("A", "guess", bad))
                self.refuse(contradictions=[{"claim": "C", "refs": [bad]}])
        self.synth(first, contradictions=[{"claim": "C", "refs": first["refs"]}])

    def test_invalid_syntheses(self):
        good = agreement("A", "guess", ref(self.approved(), "G"))
        for changes in (
            {"agreements": None}, {"agreements": ["A"]}, {"agreements": [good, good]},
            {"agreements": [{**good, "refs": []}]}, {"agreements": [{**good, "refs": ["x"]}]},
            {"agreements": [{**good, "refs": [{"report_id": "x"}]}]},
            {"agreements": [{**good, "id": ""}]}, {"agreements": [{**good, "claim": " "}]},
            {"agreements": [{**good, "mark": "fact"}]},
            {"contradictions": None}, {"contradictions": [{"claim": "C"}]},
            {"contradictions": [{"claim": "C", "refs": []}]},
            {"unknowns": None}, {"unknowns": [1]}, {"next_task": ""}, {"next_task": None},
        ):
            with self.subTest(changes=changes):
                self.refuse(**{"agreements": [good], **changes})
        self.refuse(good, line_id="line_x")
        self.refuse(good, author=" ")
        self.synth(good)

    def test_independent_sources_count_origins_through_derivations(self):
        task_id = self.task()
        findings = [
            sourced("A", self.source(task_id, "/a")), sourced("B", self.source(task_id, "/b")),
            sourced("C", self.source(task_id, "/to-c")), guess("G"),
            derived("AB", "A", "B"), derived("ALL", "AB", "C", "G"),
        ]
        first = self.submit(task_id, findings)
        self.review(task_id, {f["id"]: "holds" for f in findings})
        mirror, direct = self.sourced_report("/mirror"), self.sourced_report("/c")
        result = self.synth(
            agreement("mirror", "sourced", ref(first, "A"), ref(mirror, "F")),
            agreement("redirect", "sourced", ref(first, "C"), ref(direct, "F")),
            agreement("two", "derived", ref(first, "AB"), ref(mirror, "F")),
            agreement("three", "guess", ref(first, "ALL"), ref(direct, "F")),
            agreement("none", "guess", ref(first, "G")),
        )
        self.assertEqual(result["independent_sources"],
                         {"mirror": 1, "redirect": 1, "two": 2, "three": 3, "none": 0})

    def test_author_independence(self):
        by_alice = agreement("A", "guess", ref(self.approved(author=" Alice "), "G"))
        by_carol = ref(self.approved(author="carol"), "G")
        result = self.synth(by_alice, author="carol")
        self.assertEqual((result["independent_author"], result["overlapping_authors"]), (True, []))
        result = self.synth(by_alice, author=" ALICE")
        self.assertEqual((result["independent_author"], result["overlapping_authors"]),
                         (False, ["alice"]))
        result = self.synth(by_alice, author="Carol",
                            contradictions=[{"claim": "C", "refs": [by_carol]}])
        self.assertEqual(result["overlapping_authors"], ["carol"])

    def due(self, *extra):
        result = self.ok("synth", "due", self.line_id, *extra)
        self.assertEqual(result["due"], bool(result["reasons"]))
        return (result["reasons"], result["approved_since_last"],
                result["contradictions_since_last"])

    def test_due_threshold_and_reset(self):
        self.assertEqual(self.due(), ([], 0, 0))
        reports = [self.approved() for _ in range(2)]
        self.approved(line_id=self.new_line())
        self.assertEqual(self.due(), ([], 2, 0))
        self.assertEqual(self.due("--threshold", "2"), (["threshold_reached"], 2, 0))
        self.approved(contradicts_reports=[*reports, reports[0]])
        self.assertEqual(self.due(), (["threshold_reached", "contradiction_flagged"], 3, 2))
        self.synth()
        self.assertEqual(self.due("--threshold", "1"), ([], 0, 0))
        self.approved(contradicts_reports=[reports[0]])
        self.assertEqual(self.due(), (["contradiction_flagged"], 1, 1))
        self.refused("synth", "due", "line_x")
        self.refused("synth", "due", self.line_id, "--threshold", "0", code=2)

    def test_returning_review_does_not_flag_a_contradiction(self):
        earlier = self.approved()
        task_id = self.task()
        self.submit(task_id, [guess("G")])
        self.review(task_id, {"G": "not_supported"}, contradicts_reports=[earlier])
        self.assertEqual(self.due(), ([], 1, 0))

    def test_report_approved_after_a_synthesis_counts_as_new(self):
        task_id = self.task()
        self.submit(task_id, [guess("G")])
        self.synth()
        self.review(task_id, {"G": "holds"})
        self.assertEqual(self.due("--threshold", "1"), (["threshold_reached"], 1, 0))


if __name__ == "__main__":
    unittest.main()
