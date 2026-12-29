import unittest

from crosscheck.findings import effective_strengths, origin_groups, source_leaves

from helpers import CLITest, FixtureServer, derived, guess, report, review, sourced

QUOTE = "defect rate fell to 1.2 percent"


def synth(*agreements, contradictions=(), **changes):
    return {"agreements": list(agreements), "contradictions": list(contradictions),
            "unknowns": [], "next_task": "none needed", **changes}


def agree(item_id, mark, *refs):
    return {"id": item_id, "claim": "c", "mark": mark,
            "refs": [{"report_id": r, "finding_id": f} for r, f in refs]}


class PureLogicTest(unittest.TestCase):
    def test_strength_never_rises_through_derivation(self):
        got = effective_strengths([
            derived("D3", "D2", "S"), derived("D2", "D1"), derived("D1", "G"), guess("G"),
            sourced("S", "s1", "q"), derived("D4", "S")])
        self.assertEqual(got, {"G": 0, "D1": 0, "D2": 0, "D3": 0, "S": 2, "D4": 1})

    def test_leaves_are_transitive(self):
        got = source_leaves([derived("D2", "D1", "B"), derived("D1", "A"), guess("G"),
                             sourced("A", "s1", "q"), sourced("B", "s2", "q")])
        self.assertEqual((got["D2"], got["D1"], got["G"]), ({"s1", "s2"}, {"s1"}, set()))

    def test_origin_groups_join_transitively(self):
        rows = [("a", "u1", "h1"), ("b", "u2", "h1"), ("c", "u2", "h2"), ("d", "u3", "h3")]
        got = origin_groups([dict(zip(("source_id", "final_url", "sha256"), r)) for r in rows])
        self.assertEqual(got["a"], got["c"])
        self.assertEqual(len(set(got.values())), 2)


class ReviewTest(CLITest):
    def setUp(self):
        super().setUp()
        text = f"The {QUOTE}.".encode()
        self.web = FixtureServer({"/a": text, "/mirror": text, "/b": text + b" Second lab."})
        self.addCleanup(self.web.close)
        self.line_id = self.line()
        self.task_id = self.task(self.line_id)

    def source(self, path, task_id=None):
        return self.ok("fetch", task_id or self.task_id, self.web.url + path,
                       "--allow-loopback")["source_id"]

    def refuse(self, body, reviewer="bob", **kw):
        return self.refused("review", "submit", self.task_id, "--reviewer", reviewer,
                            self.file(body), **kw)

    def test_never_your_own(self):
        self.refuse(review(), contains="no submitted report")
        self.submit(self.task_id, report(guess("G")))
        for me in ("alice", " ALICE "):
            self.refuse(review(("G", "holds")), reviewer=me, contains="cannot review")
        self.refuse(review(), reviewer=" ")

    def test_schema_refusals(self):
        self.submit(self.task_id, report(guess("L", True), guess("G")))
        ok = ("L", "holds")
        for bad in (review(), review(("G", "holds")), review(ok, ok), review(ok, ("X", "holds")),
                    review(("L", "fine")), review(ok, counter_search_note=" "),
                    review(ok, overall_note=None), review(ok, contradicts_reports=["rep_x"]),
                    review(ok, contradicts_reports="rep_x"), []):
            self.refuse(bad)
        self.assertEqual(self.review(self.task_id, review(ok))["report_status"], "approved")

    def test_outcome_rules(self):
        for verdict, load_bearing, status, escalate in (
            ("overstated", False, "approved", False), ("overstated", True, "returned", False),
            ("not_supported", False, "returned", False),
            ("could_not_check", True, "approved", True),
            ("could_not_check", False, "approved", False),
        ):
            with self.subTest(verdict=verdict, load_bearing=load_bearing):
                task_id = self.task(self.line_id)
                self.submit(task_id, report(guess("G", load_bearing)))
                out = self.review(task_id, review(("G", verdict)))
                self.assertEqual((out["report_status"], out["needs_escalation"]),
                                 (status, escalate))
                task = self.ok("task", "show", task_id)["task"]
                self.assertEqual(task["status"], "closed" if status == "approved" else "open")
                self.assertEqual(out["checkin_id"] is None, status == "returned")

    def test_closed_task_refuses_more_work(self):
        self.approved(self.line_id)
        task_id = self.ok("task", "list")["tasks"][-1]["task_id"]
        self.refused("fetch", task_id, "http://10.0.0.1/", contains="closed")
        self.refused("report", "submit", task_id, self.file(report(guess("G"))))

    def test_single_source_warnings(self):
        for paths, warned in ((("/a",), True), (("/a", "/mirror"), True), (("/a", "/b"), False),
                              ((), False)):
            with self.subTest(paths):
                task_id = self.task(self.line_id)
                found = [sourced(f"F{i}", self.source(p, task_id), QUOTE)
                         for i, p in enumerate(paths)]
                self.submit(task_id, report(guess("G"), *found))
                out = self.review(task_id, review(*[(f["id"], "holds") for f in found]))
                self.assertEqual(out["single_source_warnings"],
                                 [f["id"] for f in found] if warned else [])

    def test_checkin_kind_and_resolution(self):
        self.approved(self.line_id, report(guess("G"), next_task=" None Needed "))
        self.approved(self.line_id, report(guess("G"), next_task="Ask a lab"))
        items = self.ok("checkin", "list")["checkins"]
        self.assertEqual([c["kind"] for c in items], ["info", "decision"])
        cid = items[1]["checkin_id"]
        out = self.ok("checkin", "approve", cid, "--action", "drop", "--note", "no")
        self.assertEqual((out["status"], out["action"], out["line_status"]),
                         ("resolved", "drop", "open"))
        self.refused("checkin", "approve", cid, "--action", "drop", contains="already")
        self.refused("checkin", "approve", "chk_x", "--action", "drop")
        done = self.ok("checkin", "list", "--line", self.line_id, "--status", "resolved")
        self.assertEqual([(c["checkin_id"], c["note"]) for c in done["checkins"]], [(cid, "no")])


class SynthesisTest(CLITest):
    def setUp(self):
        super().setUp()
        self.line_id = self.line()

    def refuse(self, body, **kw):
        self.refused("synth", "submit", self.line_id, "--author", "eve", self.file(body), **kw)

    def test_guess_cannot_be_laundered(self):
        body = report(guess("G"), derived("D1", "G"), derived("D2", "D1"))
        reports = [self.approved(self.line_id, body) for _ in range(3)]
        for fid in ("G", "D1", "D2"):
            self.refuse(synth(agree("S", "derived", *[(r, fid) for r in reports])),
                        contains="only support guess")
        out = self.ok("synth", "submit", self.line_id, "--author", "eve",
                      self.file(synth(agree("S", "guess", (reports[0], "D2")))))
        self.assertEqual(out["independent_sources"], {"S": 0})

    def test_refs_must_be_approved_known_and_hold(self):
        task_id = self.task(self.line_id)
        self.submit(task_id, report(guess("H"), guess("O"), guess("U"), guess("C")))
        self.review(task_id, review(("H", "holds"), ("O", "overstated"), ("C", "could_not_check")))
        rid = self.ok("task", "show", task_id)["reports"][0]["report_id"]
        for fid in ("O", "U", "C", "X"):
            self.refuse(synth(agree("S", "guess", (rid, fid))))
            self.refuse(synth(contradictions=[agree("", "", (rid, fid))]))
        elsewhere = self.approved(self.line("Other"))
        pending = self.submit(self.task(self.line_id), report(guess("G")))
        for other in (elsewhere, pending, "rep_x"):
            self.refuse(synth(agree("S", "guess", (other, "G"))), contains="not an approved")
        ok = agree("S", "guess", (rid, "H"))
        for bad in (synth(agree("S", "guess")), synth(ok, ok), synth(ok, next_task=""),
                    synth(ok, unknowns=None), {"agreements": [ok]}, synth({**ok, "mark": "fact"})):
            self.refuse(bad)

    def test_author_independence(self):
        rid = self.approved(self.line_id, author="Alice")
        body = self.file(synth(agree("S", "guess", (rid, "G"))))
        out = self.ok("synth", "submit", self.line_id, "--author", " ALICE", body)
        self.assertEqual((out["independent_author"], out["overlapping_authors"]),
                         (False, ["alice"]))
        out = self.ok("synth", "submit", self.line_id, "--author", "eve", body)
        self.assertEqual((out["independent_author"], out["overlapping_authors"]), (True, []))

    def test_due_counts_and_resets(self):
        first = self.approved(self.line_id)
        self.approved(self.line("Other"))
        self.assertFalse(self.ok("synth", "due", self.line_id)["due"])
        self.assertEqual(self.ok("synth", "due", self.line_id, "--threshold", 1)["reasons"],
                         ["threshold_reached"])
        self.approved(self.line_id)
        self.approved(self.line_id, contradicts=[first, first])
        out = self.ok("synth", "due", self.line_id)
        self.assertEqual(out["reasons"], ["threshold_reached", "contradiction_flagged"])
        self.assertEqual((out["approved_since_last"], out["contradictions_since_last"]), (3, 1))
        self.ok("synth", "submit", self.line_id, "--author", "eve", self.file(synth()))
        out = self.ok("synth", "due", self.line_id)
        self.assertEqual((out["due"], out["reasons"], out["approved_since_last"]), (False, [], 0))

    def test_contradiction_in_a_returning_review_is_not_counted(self):
        first = self.approved(self.line_id)
        task_id = self.task(self.line_id)
        self.submit(task_id, report(guess("G")))
        self.review(task_id, review(("G", "not_supported"), contradicts_reports=[first]))
        self.assertEqual(self.ok("synth", "due", self.line_id)["contradictions_since_last"], 0)
