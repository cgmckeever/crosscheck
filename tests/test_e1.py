"""Unit tests for Epic 1: workspace, lines, tasks, SSRF fetcher, secret scrubbing, and report verification."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

from tests.helpers import FixtureHTTPServer, make_temp_workspace, run_cli, run_cli_json, write_json


class TestEpic1(unittest.TestCase):
    def setUp(self) -> None:
        self._td, self.tmp, self.root = make_temp_workspace()

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_refuse_before_init_and_init_idempotency(self) -> None:
        rc, out, err = run_cli(["line", "list", "--json"], root=self.root)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertTrue(len(err) > 0)
        self.assertFalse(self.root.exists())

        res1 = run_cli_json(["init", "--max-source-bytes", "4096"], root=self.root)
        self.assertEqual(res1["max_source_bytes"], 4096)
        self.assertTrue(Path(res1["db_path"]).is_file())

        # Re-running init without flag preserves cap
        res2 = run_cli_json(["init"], root=self.root)
        self.assertEqual(res2["max_source_bytes"], 4096)

        # Updating cap works
        res3 = run_cli_json(["init", "--max-source-bytes", "8192"], root=self.root)
        self.assertEqual(res3["max_source_bytes"], 8192)

    def test_global_flags_before_and_after_and_clock_validation(self) -> None:
        run_cli_json(["init"], root=self.root)

        # Naive timestamp refused
        rc, out, err = run_cli(
            ["--now", "2026-01-01T10:00:00", "line", "list", "--json"], root=self.root
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("timezone", err.lower())

        # Flags after subcommand + offset converted cleanly
        res = run_cli_json(
            [
                "line",
                "create",
                "--title",
                "Test Line",
                "--goal",
                "Test Goal",
                "--now",
                "2026-01-01T12:00:00+02:00",
            ],
            root=self.root,
        )
        self.assertEqual(res["status"], "open")

    def test_lines_and_tasks_lifecycle(self) -> None:
        run_cli_json(["init"], root=self.root)
        line = run_cli_json(["line", "create", "--title", "L1", "--goal", "G1"], root=self.root)
        lid = line["line_id"]

        lines = run_cli_json(["line", "list"], root=self.root)["lines"]
        self.assertEqual(len(lines), 1)
        self.assertIsNone(lines[0]["parent_line_id"])

        task = run_cli_json(
            [
                "task",
                "create",
                "--line",
                lid,
                "--question",
                "What is X?",
                "--decision-for",
                "Decide Y",
                "--author",
                "alice",
            ],
            root=self.root,
        )
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["author"], "alice")

        tlist = run_cli_json(["task", "list", "--line", lid], root=self.root)["tasks"]
        self.assertEqual(len(tlist), 1)
        self.assertFalse(tlist[0]["scheduled"])
        self.assertIsNone(tlist[0]["schedule_id"])
        self.assertFalse(tlist[0]["late"])

        closed = run_cli_json(["line", "close", lid], root=self.root)
        self.assertEqual(closed["status"], "closed")

        rc, out, _ = run_cli(
            ["task", "create", "--line", lid, "--question", "Q2", "--decision-for", "D2", "--json"],
            root=self.root,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")

    def test_ssrf_guard_and_redirects(self) -> None:
        run_cli_json(["init"], root=self.root)
        lid = run_cli_json(["line", "create", "--title", "SSRF", "--goal", "Test"], root=self.root)["line_id"]
        tid = run_cli_json(
            ["task", "create", "--line", lid, "--question", "Q", "--decision-for", "D"],
            root=self.root,
        )["task_id"]

        blocked_urls = [
            "file:///etc/passwd",
            "ftp://example.com/a",
            "gopher://127.0.0.1:70/",
            "http://127.0.0.1:8080/x",
            "http://10.0.0.1/x",
            "http://172.16.0.1/x",
            "http://192.168.1.1/x",
            "http://100.64.0.1/x",
            "http://169.254.169.254/latest/meta-data/",
            "http://0.0.0.0/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://[::ffff:169.254.169.254]/",
        ]
        for u in blocked_urls:
            rc, out, err = run_cli(["fetch", tid, u, "--json"], root=self.root)
            self.assertEqual(rc, 1, f"URL {u} should be blocked")
            self.assertEqual(out, "")
            self.assertIn("blocked_address", err, f"URL {u} missing blocked_address: {err}")

        # Even with --allow-loopback, non-loopback private/metadata and file:// remain blocked
        for u in [
            "file:///etc/passwd",
            "http://10.0.0.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::ffff:169.254.169.254]/",
        ]:
            rc, out, err = run_cli(["fetch", tid, u, "--allow-loopback", "--json"], root=self.root)
            self.assertEqual(rc, 1)
            self.assertIn("blocked_address", err)

        routes = {
            "/ok": (200, {"Content-Type": "text/plain"}, b"Direct loopback fixture content for verification."),
            "/redir-ok": (302, {"Location": "/ok"}, b""),
            "/redir-meta": (302, {"Location": "http://169.254.169.254/latest"}, b""),
            "/redir-file": (302, {"Location": "file:///etc/passwd"}, b""),
            "/redir-noloc": (302, {}, b""),
            "/loop": (302, {"Location": "/loop"}, b""),
            "/notfound": (404, {}, b"missing"),
        }
        with FixtureHTTPServer(routes) as srv:
            # Succeeds even with hostile proxy env vars set
            res = run_cli_json(
                ["fetch", tid, f"{srv.base_url}/redir-ok", "--allow-loopback"],
                root=self.root,
                env={"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1"},
            )
            self.assertEqual(res["final_url"], f"{srv.base_url}/ok")
            self.assertFalse(res["truncated"])

            # Redirect to metadata or file:// blocked with blocked_address
            for path in ("/redir-meta", "/redir-file"):
                rc, out, err = run_cli(
                    ["fetch", tid, f"{srv.base_url}{path}", "--allow-loopback", "--json"],
                    root=self.root,
                )
                self.assertEqual(rc, 1)
                self.assertEqual(out, "")
                self.assertIn("blocked_address", err)

            # Non-SSRF failures must NOT include blocked_address
            for path in ("/redir-noloc", "/loop", "/notfound"):
                rc, out, err = run_cli(
                    ["fetch", tid, f"{srv.base_url}{path}", "--allow-loopback", "--json"],
                    root=self.root,
                )
                self.assertEqual(rc, 1)
                self.assertEqual(out, "")
                self.assertNotIn("blocked_address", err)

    def test_secret_scrubbing_truncation_and_quote_verification(self) -> None:
        run_cli_json(["init"], root=self.root)
        lid = run_cli_json(["line", "create", "--title", "L", "--goal", "G"], root=self.root)["line_id"]
        tid = run_cli_json(
            ["task", "create", "--line", lid, "--question", "Q", "--decision-for", "D", "--author", "alice"],
            root=self.root,
        )["task_id"]

        body = (
            "Public fact: CrossCheck verifies every quote verbatim across newlines.\n"
            "-----BEGIN RSA PRIVATE KEY-----\nSECRETKEYDATA\n-----END RSA PRIVATE KEY-----\n"
            "anthropic=sk-ant-1234567890abcd\n"
            "openai=sk-1234567890abcdef1234\n"
            "github=ghp_1234567890abcdef1234\n"
            "aws=AKIAIOSFODNN7EXAMPLE\n"
            "auth=Bearer eyJhbGciOiJIUzI1NiJ9.payload\n"
        ).encode("utf-8")

        trunc_pem = (
            b"Clean header text before key.\n"
            b"-----BEGIN PRIVATE KEY-----\nUNTERMINATED_SECRET_TAIL_DATA_HERE_1234567890"
        )

        with FixtureHTTPServer(
            {
                "/doc": (200, {"Content-Type": "text/plain"}, body),
                "/trunc": (200, {"Content-Type": "text/plain"}, trunc_pem),
            }
        ) as srv:
            src = run_cli_json(["fetch", tid, f"{srv.base_url}/doc", "--allow-loopback"], root=self.root)
            self.assertEqual(src["redactions_count"], 6)
            saved = Path(src["file_path"]).read_text(encoding="utf-8")
            self.assertEqual(hashlib.sha256(saved.encode("utf-8")).hexdigest(), src["sha256"])
            self.assertNotIn("SECRETKEYDATA", saved)
            self.assertNotIn("sk-ant-", saved)
            self.assertNotIn("ghp_", saved)
            self.assertNotIn("AKIA", saved)
            self.assertNotIn("eyJhbGci", saved)

            tsrc = run_cli_json(
                ["fetch", tid, f"{srv.base_url}/trunc", "--allow-loopback", "--max-bytes", "65"],
                root=self.root,
            )
            self.assertTrue(tsrc["truncated"])
            self.assertEqual(tsrc["redactions_count"], 1)
            tsaved = Path(tsrc["file_path"]).read_text(encoding="utf-8")
            self.assertNotIn("UNTERMINATED", tsaved)
            self.assertTrue(tsaved.endswith("\n[TRUNCATED]\n"))

        # Valid report with whitespace-normalized quote + derived finding + guess
        rep = {
            "question": "Q",
            "answer": "CrossCheck verifies quotes.",
            "findings": [
                {
                    "id": "f1",
                    "claim": "CrossCheck checks verbatim quotes.",
                    "mark": "sourced",
                    "load_bearing": True,
                    "source_id": src["source_id"],
                    "read_date": "2026-01-01",
                    "quote": "CrossCheck   verifies every\nquote verbatim",
                },
                {
                    "id": "f2",
                    "claim": "Derived claim from f1.",
                    "mark": "derived",
                    "load_bearing": False,
                    "derived_from": ["f1"],
                    "derivation": "Follows directly from f1.",
                },
                {
                    "id": "f3",
                    "claim": "Speculative guess.",
                    "mark": "guess",
                    "load_bearing": False,
                },
            ],
            "confidence": "high",
            "confidence_why": "Direct verbatim quote.",
            "not_found": [],
            "next_task": "none needed",
        }

        # Bad quote refused
        bad_rep = dict(rep)
        bad_rep["findings"] = [dict(rep["findings"][0], quote="CrossCheck verifies EVERY single altered quote")]
        p_bad = write_json(self.tmp, "bad.json", bad_rep)
        rc, out, _ = run_cli(["report", "submit", tid, str(p_bad), "--json"], root=self.root)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")

        # Quote containing [REDACTED] refused
        red_rep = dict(rep)
        red_rep["findings"] = [dict(rep["findings"][0], quote="anthropic=[REDACTED] openai")]
        p_red = write_json(self.tmp, "red.json", red_rep)
        rc, _, _ = run_cli(["report", "submit", tid, str(p_red), "--json"], root=self.root)
        self.assertEqual(rc, 1)

        # Cycle in derived_from refused
        cyc_rep = dict(rep)
        cyc_rep["findings"] = [
            {
                "id": "a",
                "claim": "A",
                "mark": "derived",
                "load_bearing": True,
                "derived_from": ["b"],
                "derivation": "from b",
            },
            {
                "id": "b",
                "claim": "B",
                "mark": "derived",
                "load_bearing": True,
                "derived_from": ["a"],
                "derivation": "from a",
            },
        ]
        p_cyc = write_json(self.tmp, "cyc.json", cyc_rep)
        rc, _, _ = run_cli(["report", "submit", tid, str(p_cyc), "--json"], root=self.root)
        self.assertEqual(rc, 1)

        # Tamper check on disk refuses submission
        orig_bytes = Path(src["file_path"]).read_bytes()
        Path(src["file_path"]).write_bytes(orig_bytes + b" tampered")
        p_ok = write_json(self.tmp, "ok.json", rep)
        rc, _, err = run_cli(["report", "submit", tid, str(p_ok), "--json"], root=self.root)
        self.assertEqual(rc, 1)
        self.assertIn("sha256", err.lower())
        Path(src["file_path"]).write_bytes(orig_bytes)

        # Valid submission succeeds
        sub = run_cli_json(["report", "submit", tid, str(p_ok), "--no-changed"], root=self.root)
        self.assertEqual(sub["status"], "submitted")
        self.assertEqual(sub["author"], "alice")
        self.assertFalse(sub["changed"])
        self.assertTrue(Path(sub["report_path"]).is_file())

        # Second submission while submitted is refused
        rc, _, _ = run_cli(["report", "submit", tid, str(p_ok), "--json"], root=self.root)
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
