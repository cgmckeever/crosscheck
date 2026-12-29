import unittest

from helpers import FACT, Case, derived, guess, sourced


class Reviews(Case):
    def setUp(self):
        super().setUp()
        self.ln = self.line()
        self.job = self.task(self.ln)

    def send(self, review, reviewer="bob"):
        return self.ok("review", "submit", self.job, "--reviewer", reviewer, self.file(review))

    def refuse(self, review, says=""):
        self.refused("review", "submit", self.job, "--reviewer", "bob", self.file(review), says=says)

    def test_refusals(self):
        report = self.report(guess("A", True), guess("B"))
        self.refuse(self.review(report), "no submitted report")
        self.submit(self.job, report, "--author", "Alice")
        good = self.review(report)
        self.refused("review", "submit", self.job, "--reviewer", " aLICE ", self.file(good), says="wrote")
        self.refuse({**good, "checks": good["checks"][1:]}, "not checked: A")
        self.refuse({**good, "checks": good["checks"] + good["checks"][:1]}, "twice")
        self.refuse({**good, "checks": [*good["checks"], {"finding_id": "Z", "verdict": "holds", "note": ""}]})
        self.refuse({**good, "counter_search_note": ""})
        self.refuse({k: v for k, v in good.items() if k != "overall_note"})
        self.refuse(self.review(report, "fine"))
        self.refuse({**good, "contradicts_reports": ["rep_x"]}, "not an approved report")

    def test_outcomes(self):
        report = self.report(guess("A", True), guess("B"))
        cases = [
            ("holds", "not_supported", "returned", False),
            ("overstated", "holds", "returned", False),
            ("holds", "overstated", "approved", False),
            ("could_not_check", "could_not_check", "approved", True),
        ]
        for first, second, status, escalate in cases:
            with self.subTest(first=first, second=second):
                self.job = self.task(self.ln)
                self.submit(self.job, report)
                review = self.review(report)
                review["checks"][0]["verdict"], review["checks"][1]["verdict"] = first, second
                out = self.send(review)
                self.assertEqual((out["report_status"], out["needs_escalation"]), (status, escalate))
                self.assertEqual(out["checkin_id"] is None, status == "returned")
                task = self.ok("task", "show", self.job)["task"]["status"]
                self.assertEqual(task, "open" if status == "returned" else "closed")

    def test_checkin_kind_and_charter_silence(self):
        self.approve(self.ln, next_task="  None Needed ")
        self.approve(self.ln, next_task="Ask more")
        self.assertEqual([c["kind"] for c in self.checkins(self.ln)], ["info", "decision"])
        self.charter(self.ln)
        self.approve(self.ln, next_task="Ask more")
        self.assertEqual(len(self.checkins(self.ln)), 2)

    def test_single_source_warnings_are_transitive(self):
        base = self.serve(a=FACT, b=FACT, c=FACT + " Lab two.")
        a = self.fetch(self.job, f"{base}/a")["source_id"]
        b = self.fetch(self.job, f"{base}/b")["source_id"]
        c = self.fetch(self.job, f"{base}/c")["source_id"]
        report = self.report(sourced(a), sourced(b, fid="F2"), sourced(c, fid="F3", load_bearing=False))
        self.submit(self.job, report)
        # a and b differ by URL but share content; c is separate yet not load-bearing.
        self.assertEqual(self.send(self.review(report, "not_supported"))["single_source_warnings"], ["F1", "F2"])
        report["findings"][2]["load_bearing"] = True
        self.submit(self.job, report)
        self.assertEqual(self.send(self.review(report, "not_supported"))["single_source_warnings"], [])
        # /b now serves c's text: url(b) links the first hash to c's hash, joining all three.
        self.server.pages["/b"] = self.server.pages["/c"]
        self.fetch(self.job, f"{base}/b")
        self.submit(self.job, report)
        self.assertEqual(self.send(self.review(report))["single_source_warnings"], ["F1", "F2", "F3"])

    def test_checkin_resolution(self):
        self.approve(self.ln, next_task="More")
        checkin = self.checkins()[0]["checkin_id"]
        out = self.ok("checkin", "approve", checkin, "--action", "continue", "--note", "go")
        self.assertEqual((out["status"], out["line_status"]), ("resolved", "open"))
        self.refused("checkin", "approve", checkin, "--action", "continue", says="already")
        self.refused("checkin", "approve", "nope", "--action", "drop")
        self.refused("checkin", "approve", checkin, "--action", "maybe", code=2)
        self.assertEqual(self.checkins(), [])
        self.assertEqual(self.checkins(status="resolved")[0]["note"], "go")


class Synthesis(Case):
    def setUp(self):
        super().setUp()
        self.ln = self.line()

    def synth(self, *agreements, **fields):
        return {"agreements": list(agreements), "contradictions": [], "unknowns": [], "next_task": "x", **fields}

    def item(self, mark, *refs, iid="S1"):
        return {
            "id": iid, "claim": "C", "mark": mark,
            "refs": [{"report_id": report, "finding_id": finding} for report, finding in refs],
        }

    def refuse(self, synth, says=""):
        self.refused("synth", "submit", self.ln, "--author", "eve", self.file(synth), says=says)

    def send(self, synth, author="eve"):
        return self.ok("synth", "submit", self.ln, "--author", author, self.file(synth))

    def test_strength_never_rises(self):
        base = self.serve(a=FACT)
        task = self.task(self.ln)
        source = self.fetch(task, f"{base}/a")["source_id"]
        findings = [
            sourced(source), guess(), derived("D1", "F1"), derived("D2", "D1", "G1"), derived("D3", "D2"),
        ]
        one = self.approve(self.ln, *findings, task=task)
        two = self.approve(self.ln, guess())
        for mark, refs in (
            ("sourced", [(one, "D1")]), ("derived", [(one, "D3")]), ("derived", [(one, "G1"), (two, "G1")]),
            ("sourced", [(one, "F1"), (one, "G1")]),
        ):
            with self.subTest(mark=mark, refs=refs):
                self.refuse(self.synth(self.item(mark, *refs)), "weakest")
        out = self.send(
            self.synth(
                self.item("sourced", (one, "F1"), iid="A"), self.item("derived", (one, "D1"), iid="B"),
                self.item("guess", (one, "D3"), iid="C"), self.item("guess", (two, "G1"), iid="D"),
            ),
            author=" ALICE",
        )
        self.assertEqual(out["independent_sources"], {"A": 1, "B": 1, "C": 1, "D": 0})
        self.assertEqual((out["independent_author"], out["overlapping_authors"]), (False, ["alice"]))

    def test_reference_rules(self):
        good = self.approve(self.ln, guess("A"), guess("B"), review={"checks": [
            {"finding_id": "A", "verdict": "overstated", "note": ""}]})
        self.refuse(self.synth(self.item("guess", (good, "A"))), "overstated")
        self.refuse(self.synth(self.item("guess", (good, "B"))), "never checked")
        self.refuse(self.synth(self.item("guess", (good, "Z"))), "no finding")
        self.refuse(self.synth(self.item("guess")), "empty")
        elsewhere = self.approve(self.line())
        self.refuse(self.synth(self.item("guess", (elsewhere, "G1"))), "not an approved")
        bad = {"claim": "x", "refs": [{"report_id": good, "finding_id": "A"}]}
        self.refuse(self.synth(contradictions=[bad]), "overstated")
        self.refuse(self.synth(next_task=""))

    def test_due(self):
        def due(*extra):
            out = self.ok("synth", "due", self.ln, *extra)
            return out["due"], out["reasons"], out["approved_since_last"], out["contradictions_since_last"]

        first = self.approve(self.ln)
        self.assertEqual(due(), (False, [], 1, 0))
        # A returned report's contradiction flag does not count.
        task, report = self.task(self.ln), self.report(guess(load_bearing=True))
        self.submit(task, report)
        flag = self.review(report, "not_supported", contradicts_reports=[first])
        self.ok("review", "submit", task, "--reviewer", "bob", self.file(flag))
        self.assertEqual(due(), (False, [], 1, 0))
        # This one is submitted before the synthesis and approved after it.
        self.submit(task, report)
        self.send(self.synth())
        self.assertEqual(due(), (False, [], 0, 0))
        flag = self.review(report, contradicts_reports=[first, first])
        self.ok("review", "submit", task, "--reviewer", "bob", self.file(flag))
        self.assertEqual(due(), (True, ["contradiction_flagged"], 1, 1))
        self.assertEqual(due("--threshold", 1)[1], ["threshold_reached", "contradiction_flagged"])


if __name__ == "__main__":
    unittest.main()
