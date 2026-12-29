"""Unit tests for Epic 2: Source-Checker review, check-ins, origin grouping, and epistemic synthesis."""

from __future__ import annotations

import unittest

from tests.helpers import FixtureHTTPServer, make_temp_workspace, run_cli, run_cli_json, write_json


class TestEpic2(unittest.TestCase):
    def setUp(self) -> None:
        self._td, self.tmp, self.root = make_temp_workspace()
        run_cli_json(["init"], root=self.root)
        self.line_id = run_cli_json(
            ["line", "create", "--title", "E2 Line", "--goal", "Verify epistemic rules"],
            root=self.root,
        )["line_id"]

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_independent_review_return_resubmit_and_single_source_union_find(self) -> None:
        routes = {
            "/src-a": (200, {}, b"Alpha vendor supports TLS 1.3 across all production clusters."),
            "/src-a-mirror": (200, {}, b"Alpha vendor supports TLS 1.3 across all production clusters."),
            "/src-b": (200, {}, b"Independent audit confirms Alpha vendor enabled TLS 1.3 globally."),
        }
        with FixtureHTTPServer(routes) as srv:
            t1 = run_cli_json(
                [
                    "task",
                    "create",
                    "--line",
                    self.line_id,
                    "--question",
                    "TLS support?",
                    "--decision-for",
                    "Vendor pick",
                    "--author",
                    "Alice",
                ],
                root=self.root,
            )["task_id"]
            s1 = run_cli_json(["fetch", t1, f"{srv.base_url}/src-a", "--allow-loopback"], root=self.root)["source_id"]
            s2 = run_cli_json(["fetch", t1, f"{srv.base_url}/src-a-mirror", "--allow-loopback"], root=self.root)["source_id"]

            rep1 = write_json(
                self.tmp,
                "r1.json",
                {
                    "question": "TLS support?",
                    "answer": "Yes.",
                    "findings": [
                        {
                            "id": "f1",
                            "claim": "Vendor supports TLS 1.3",
                            "mark": "sourced",
                            "load_bearing": True,
                            "source_id": s1,
                            "read_date": "2026-01-01",
                            "quote": "Alpha vendor supports TLS 1.3 across all",
                        },
                        {
                            "id": "f2",
                            "claim": "Mirror confirms TLS 1.3",
                            "mark": "sourced",
                            "load_bearing": True,
                            "source_id": s2,
                            "read_date": "2026-01-01",
                            "quote": "Alpha vendor supports TLS 1.3 across all",
                        },
                    ],
                    "confidence": "medium",
                    "confidence_why": "Two pages.",
                    "not_found": [],
                    "next_task": "Check independent audit",
                },
            )
            run_cli_json(["report", "submit", t1, str(rep1)], root=self.root)

            # Never-your-own (case-insensitive)
            rev_ok = write_json(
                self.tmp,
                "rev_ok.json",
                {
                    "checks": [
                        {"finding_id": "f1", "verdict": "holds", "note": "ok"},
                        {"finding_id": "f2", "verdict": "holds", "note": "ok"},
                    ],
                    "counter_search_note": "Looked for counter examples.",
                    "overall_note": "",
                },
            )
            rc, out, _ = run_cli(
                ["review", "submit", t1, "--reviewer", " alice ", str(rev_ok), "--json"],
                root=self.root,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(out, "")

            # Return on overstated load-bearing finding
            rev_ret = write_json(
                self.tmp,
                "rev_ret.json",
                {
                    "checks": [
                        {"finding_id": "f1", "verdict": "overstated", "note": "too strong"},
                        {"finding_id": "f2", "verdict": "holds", "note": "ok"},
                    ],
                    "counter_search_note": "Checked.",
                    "overall_note": "Needs revision.",
                },
            )
            r_ret = run_cli_json(
                ["review", "submit", t1, "--reviewer", "bob", str(rev_ret)],
                root=self.root,
            )
            self.assertEqual(r_ret["report_status"], "returned")
            self.assertIsNone(r_ret["checkin_id"])

            # Resubmission allowed after return
            run_cli_json(["report", "submit", t1, str(rep1)], root=self.root)
            r_app = run_cli_json(
                ["review", "submit", t1, "--reviewer", "bob", str(rev_ok)],
                root=self.root,
            )
            self.assertEqual(r_app["report_status"], "approved")
            # s1 and s2 have identical sha256 -> 1 origin group -> single_source_warnings!
            self.assertEqual(r_app["single_source_warnings"], ["f1", "f2"])
            self.assertIsNotNone(r_app["checkin_id"])

            # Verify check-in created as decision and can be resolved
            chks = run_cli_json(["checkin", "list", "--line", self.line_id, "--status", "open"], root=self.root)["checkins"]
            self.assertEqual(len(chks), 1)
            self.assertEqual(chks[0]["kind"], "decision")
            resolved = run_cli_json(
                ["checkin", "approve", chks[0]["checkin_id"], "--action", "continue", "--note", "noted"],
                root=self.root,
            )
            self.assertEqual(resolved["status"], "resolved")
            self.assertEqual(resolved["line_status"], "open")

            # Second task with genuinely independent second source -> no single_source_warnings
            t2 = run_cli_json(
                [
                    "task",
                    "create",
                    "--line",
                    self.line_id,
                    "--question",
                    "Audit?",
                    "--decision-for",
                    "Vendor pick",
                    "--author",
                    "carol",
                ],
                root=self.root,
            )["task_id"]
            s3 = run_cli_json(["fetch", t2, f"{srv.base_url}/src-a", "--allow-loopback"], root=self.root)["source_id"]
            s4 = run_cli_json(["fetch", t2, f"{srv.base_url}/src-b", "--allow-loopback"], root=self.root)["source_id"]
            rep2 = write_json(
                self.tmp,
                "r2.json",
                {
                    "question": "Audit?",
                    "answer": "Confirmed.",
                    "findings": [
                        {
                            "id": "g1",
                            "claim": "Vendor claim",
                            "mark": "sourced",
                            "load_bearing": True,
                            "source_id": s3,
                            "read_date": "2026-01-01",
                            "quote": "Alpha vendor supports TLS 1.3 across all",
                        },
                        {
                            "id": "g2",
                            "claim": "Audit claim",
                            "mark": "sourced",
                            "load_bearing": True,
                            "source_id": s4,
                            "read_date": "2026-01-01",
                            "quote": "Independent audit confirms Alpha vendor enabled",
                        },
                    ],
                    "confidence": "high",
                    "confidence_why": "Two independent sources.",
                    "not_found": [],
                    "next_task": "none needed",
                },
            )
            run_cli_json(["report", "submit", t2, str(rep2)], root=self.root)
            rev2 = write_json(
                self.tmp,
                "rev2.json",
                {
                    "checks": [
                        {"finding_id": "g1", "verdict": "holds", "note": "ok"},
                        {"finding_id": "g2", "verdict": "could_not_check", "note": "behind NDA"},
                    ],
                    "counter_search_note": "Checked.",
                    "overall_note": "",
                    "contradicts_reports": [r_app["report_id"]],
                },
            )
            r2_app = run_cli_json(
                ["review", "submit", t2, "--reviewer", "dave", str(rev2)],
                root=self.root,
            )
            self.assertEqual(r2_app["report_status"], "approved")
            self.assertTrue(r2_app["needs_escalation"])
            self.assertEqual(r2_app["single_source_warnings"], [])

            # synth due triggers on contradiction_flagged even below threshold=3
            due = run_cli_json(["synth", "due", self.line_id], root=self.root)
            self.assertTrue(due["due"])
            self.assertEqual(due["reasons"], ["contradiction_flagged"])
            self.assertEqual(due["approved_since_last"], 2)
            self.assertEqual(due["contradictions_since_last"], 1)

    def test_epistemic_non_inflation_and_guess_laundering_blocked(self) -> None:
        routes = {
            "/s1": (200, {}, b"Verified metric: throughput reached 1200 requests per second."),
            "/s1-copy": (200, {}, b"Verified metric: throughput reached 1200 requests per second."),
            "/s2": (200, {}, b"Second benchmark recorded 1180 requests per second under load."),
        }
        with FixtureHTTPServer(routes) as srv:
            t1 = run_cli_json(
                ["task", "create", "--line", self.line_id, "--question", "Q1", "--decision-for", "D1", "--author", "alice"],
                root=self.root,
            )["task_id"]
            s1 = run_cli_json(["fetch", t1, f"{srv.base_url}/s1", "--allow-loopback"], root=self.root)["source_id"]
            s1_copy = run_cli_json(["fetch", t1, f"{srv.base_url}/s1-copy", "--allow-loopback"], root=self.root)["source_id"]
            s2 = run_cli_json(["fetch", t1, f"{srv.base_url}/s2", "--allow-loopback"], root=self.root)["source_id"]

            rep = write_json(
                self.tmp,
                "rep_launder.json",
                {
                    "question": "Q1",
                    "answer": "Mixed evidence.",
                    "findings": [
                        {
                            "id": "src1",
                            "claim": "Benchmark 1",
                            "mark": "sourced",
                            "load_bearing": True,
                            "source_id": s1,
                            "read_date": "2026-01-01",
                            "quote": "throughput reached 1200 requests per second",
                        },
                        {
                            "id": "src1_dup",
                            "claim": "Benchmark 1 duplicate",
                            "mark": "sourced",
                            "load_bearing": False,
                            "source_id": s1_copy,
                            "read_date": "2026-01-01",
                            "quote": "throughput reached 1200 requests per second",
                        },
                        {
                            "id": "src2",
                            "claim": "Benchmark 2",
                            "mark": "sourced",
                            "load_bearing": True,
                            "source_id": s2,
                            "read_date": "2026-01-01",
                            "quote": "recorded 1180 requests per second under load",
                        },
                        {
                            "id": "g1",
                            "claim": "Probably scales linearly.",
                            "mark": "guess",
                            "load_bearing": False,
                        },
                        {
                            "id": "d_laundered",
                            "claim": "Therefore 2 nodes reach 2400 rps.",
                            "mark": "derived",
                            "load_bearing": False,
                            "derived_from": ["src1", "g1"],
                            "derivation": "Combines src1 with guess g1.",
                        },
                        {
                            "id": "d_clean",
                            "claim": "Average is ~1190 rps.",
                            "mark": "derived",
                            "load_bearing": False,
                            "derived_from": ["src1", "src1_dup", "src2"],
                            "derivation": "Mean of both benchmarks.",
                        },
                    ],
                    "confidence": "medium",
                    "confidence_why": "Benchmarks plus guess.",
                    "not_found": [],
                    "next_task": "none needed",
                },
            )
            rep_id = run_cli_json(["report", "submit", t1, str(rep)], root=self.root)["report_id"]
            rev = write_json(
                self.tmp,
                "rev_all.json",
                {
                    "checks": [
                        {"finding_id": fid, "verdict": "holds", "note": "ok"}
                        for fid in ("src1", "src1_dup", "src2", "g1", "d_laundered", "d_clean")
                    ],
                    "counter_search_note": "Checked.",
                    "overall_note": "",
                },
            )
            run_cli_json(["review", "submit", t1, "--reviewer", "bob", str(rev)], root=self.root)

            # Attempting to promote laundered derived-from-guess to 'derived' MUST be refused!
            bad_synth = write_json(
                self.tmp,
                "bad_synth.json",
                {
                    "agreements": [
                        {
                            "id": "a1",
                            "claim": "2400 rps",
                            "mark": "derived",
                            "refs": [{"report_id": rep_id, "finding_id": "d_laundered"}],
                        }
                    ],
                    "contradictions": [],
                    "unknowns": [],
                    "next_task": "none needed",
                },
            )
            rc, out, _ = run_cli(
                ["synth", "submit", self.line_id, "--author", "synth_agent", str(bad_synth), "--json"],
                root=self.root,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(out, "")

            # Valid synthesis keeping laundered claim as 'guess' and clean derived as 'derived'
            ok_synth = write_json(
                self.tmp,
                "ok_synth.json",
                {
                    "agreements": [
                        {
                            "id": "a_guess",
                            "claim": "Linear scaling hypothesis",
                            "mark": "guess",
                            "refs": [{"report_id": rep_id, "finding_id": "d_laundered"}],
                        },
                        {
                            "id": "a_derived",
                            "claim": "Around 1190 rps",
                            "mark": "derived",
                            "refs": [{"report_id": rep_id, "finding_id": "d_clean"}],
                        },
                    ],
                    "contradictions": [],
                    "unknowns": ["Multi-node scaling"],
                    "next_task": "none needed",
                },
            )
            res = run_cli_json(
                ["synth", "submit", self.line_id, "--author", "synth_agent", str(ok_synth)],
                root=self.root,
            )
            # s1 and s1_copy share sha256 -> only 2 independent origins for a_derived (s1/s1_copy + s2)
            self.assertEqual(res["independent_sources"]["a_derived"], 2)
            self.assertEqual(res["independent_sources"]["a_guess"], 1)
            self.assertTrue(res["independent_author"])
            self.assertEqual(res["overlapping_authors"], [])

            # Overlapping author flagged when author matches report author
            res_overlap = run_cli_json(
                ["synth", "submit", self.line_id, "--author", "ALICE", str(ok_synth)],
                root=self.root,
            )
            self.assertFalse(res_overlap["independent_author"])
            self.assertEqual(res_overlap["overlapping_authors"], ["alice"])

            # After synthesis, synth due resets to False
            due_after = run_cli_json(["synth", "due", self.line_id], root=self.root)
            self.assertFalse(due_after["due"])
            self.assertEqual(due_after["approved_since_last"], 0)


if __name__ == "__main__":
    unittest.main()
