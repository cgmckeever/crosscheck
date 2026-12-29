import hashlib
import ipaddress
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import FACT, REPO, Case, derived, guess, sourced

from crosscheck import fetcher
from crosscheck.util import Refusal


class Basics(Case):
    def test_init_keeps_and_updates_cap(self):
        self.assertEqual(self.ok("init")["max_source_bytes"], 65536)
        self.assertEqual(self.ok("init", "--max-source-bytes", 99)["max_source_bytes"], 99)
        self.assertEqual(self.ok("init")["max_source_bytes"], 99)
        self.assertEqual(self.sql("PRAGMA journal_mode"), [("wal",)])

    def test_commands_before_init_create_nothing(self):
        self.root = self.tmp / "absent"
        self.assertEqual(self.call("line", "list")[0], 1)
        self.assertFalse(self.root.exists())

    def test_global_flags_anywhere_and_root_precedence(self):
        env = {**os.environ, "CROSSCHECK_ROOT": str(self.tmp / "wrong")}
        for args in (
            ["--root", self.root, "--json", "--now", "2026-01-01T00:00:00Z", "line", "list"],
            ["line", "list", "--root", self.root, "--json", "--now", "2026-01-01T00:00:00+00:00"],
        ):
            done = subprocess.run(
                [sys.executable, "-m", "crosscheck", *map(str, args)], cwd=REPO, env=env, capture_output=True, text=True
            )
            self.assertEqual((done.returncode, done.stdout), (0, '{"lines": []}\n'), done.stderr)

    def test_bad_clock_refused_everywhere(self):
        self.refused("line", "list", "--now", "2026-01-01T00:00:00", says="timezone")
        self.refused("line", "create", "--title", "a", "--goal", "b", "--now", "", says="timestamp")
        os.environ["CROSSCHECK_NOW"] = "nonsense"
        self.refused("status")

    def test_argument_errors_exit_2(self):
        self.refused("line", "create", code=2)
        self.refused(code=2)

    def test_text_output(self):
        self.line("Hello")
        done = subprocess.run(
            [sys.executable, "-m", "crosscheck", "--root", self.root, "line", "list"],
            cwd=REPO, capture_output=True, text=True,
        )
        self.assertIn("title: Hello", done.stdout)

    def test_line_and_task_lifecycle(self):
        line = self.line()
        task = self.task(line, author=" ")
        row = self.ok("task", "list", "--line", line)["tasks"][0]
        self.assertEqual(
            (row["task_id"], row["author"], row["scheduled"], row["schedule_id"], row["late"]),
            (task, None, False, None, False),
        )
        self.refused("line", "create", "--title", " ", "--goal", "g")
        self.ok("line", "close", line)
        self.refused("line", "close", line)
        self.refused("task", "create", "--line", line, "--question", "q", "--decision-for", "d")
        self.refused("fetch", task, "http://127.0.0.1/", says="not open")
        self.refused("report", "submit", task, self.file(self.report()), "--author", "a", says="not open")


class Fetching(Case):
    def setUp(self):
        super().setUp()
        self.job = self.task(self.line())

    def test_blocked_addresses(self):
        for url in (
            "file:///etc/passwd", "ftp://example.com/", "gopher://x/",
            "http://127.0.0.1/", "http://localhost/", "http://10.0.0.1/", "http://172.16.0.1/",
            "http://192.168.1.1/", "http://100.64.0.1/", "http://169.254.169.254/", "http://0.0.0.0/",
            "http://224.0.0.1/", "http://240.0.0.1/", "http://[::1]/", "http://[::]/", "http://[fc00::1]/",
            "http://[fe80::1]/", "http://[ff02::1]/", "http://[::ffff:127.0.0.1]/",
            "http://[::ffff:169.254.169.254]/", "http://[2002:7f00:1::]/", "http://user@127.0.0.1/",
        ):
            with self.subTest(url):
                self.refused("fetch", self.job, url, says="blocked_address")

    def test_allow_loopback_opens_only_loopback(self):
        for url in ("http://10.0.0.1/", "http://169.254.169.254/", "http://[::ffff:10.0.0.1]/", "file:///x"):
            with self.subTest(url):
                self.refused("fetch", self.job, url, "--allow-loopback", says="blocked_address")

    def test_one_bad_dns_answer_refuses_host_and_good_ones_are_pinned(self):
        def answers(*ips):
            infos = [(2, 1, 6, "", (ip, 80)) for ip in ips]
            return mock.patch.object(fetcher.socket, "getaddrinfo", return_value=infos)

        with answers("93.184.216.34", "10.0.0.1"), self.assertRaisesRegex(Refusal, "blocked_address"):
            fetcher.resolve("mixed.test", 80, False)
        with answers("93.184.216.34", "8.8.8.8"):
            self.assertEqual(fetcher.resolve("good.test", 80, False), ["93.184.216.34", "8.8.8.8"])
        public = ipaddress.ip_address("8.8.8.8")
        self.assertEqual(fetcher.check_ip(public, False), public)

    def test_dns_failure_is_not_blocked(self):
        with mock.patch.object(fetcher.socket, "getaddrinfo", side_effect=OSError("offline")):
            self.assertNotIn("blocked_address", self.refused("fetch", self.job, "http://nowhere.test/"))

    def test_saves_hash_locked_copy_ignoring_proxies(self):
        base = self.serve(a="line one\r\n" + FACT)
        os.environ["HTTP_PROXY"] = os.environ["http_proxy"] = "http://127.0.0.1:1"
        got = self.fetch(self.job, f"{base}/a#part".replace("127.0.0.1", "localhost"))
        data = Path(got["file_path"]).read_bytes()
        self.assertEqual(data, b"line one\r\n" + FACT.encode())
        self.assertEqual(got["sha256"], hashlib.sha256(data).hexdigest())
        self.assertTrue(got["final_url"].endswith("/a"))
        self.assertEqual((got["truncated"], got["redactions_count"]), (False, 0))
        self.assertEqual(self.ok("task", "show", self.job)["sources"][0]["sha256"], got["sha256"])

    def test_redirects(self):
        pages = {f"hop{n}": (302, {"Location": f"hop{n + 1}"}, b"") for n in range(6)}
        pages["hop6"] = "x" * 20
        for code in (301, 303, 307, 308):
            pages[f"r{code}"] = (code, {"Location": "/hop6"}, b"")
        pages.update(
            private=(302, {"Location": "http://10.0.0.1/"}, b""),
            scheme=(302, {"Location": "file:///etc/passwd"}, b""),
            odd=(300, {"Location": "/hop6"}, b""),
            nowhere=(302, {}, b""),
            broken=(500, {}, b""),
            short=(200, {"Content-Length": "50"}, b"cut off"),
        )
        base = self.serve(**pages)
        self.assertEqual(self.fetch(self.job, f"{base}/hop1")["final_url"], f"{base}/hop6")
        for code in (301, 303, 307, 308):
            self.fetch(self.job, f"{base}/r{code}")
        for name in ("private", "scheme"):
            self.refused("fetch", self.job, f"{base}/{name}", "--allow-loopback", says="blocked_address")
        for name in ("hop0", "odd", "nowhere", "broken", "missing", "short"):
            with self.subTest(name):
                err = self.refused("fetch", self.job, f"{base}/{name}", "--allow-loopback")
                self.assertNotIn("blocked_address", err)

    def test_truncation_boundary(self):
        base = self.serve(a="x" * 100)
        self.assertFalse(self.fetch(self.job, f"{base}/a", "--max-bytes", 100)["truncated"])
        cut = self.fetch(self.job, f"{base}/a", "--max-bytes", 99)
        self.assertTrue(cut["truncated"])
        self.assertEqual(Path(cut["file_path"]).read_text(), "x" * 99 + "\n[TRUNCATED]\n")

    def test_scrub(self):
        key = "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----"
        samples = [
            key, "sk-ant-abcdefgh1", "sk-" + "a" * 16, "ghp_" + "b" * 16, "AKIA" + "C" * 16, "Bearer abcdefghijkl",
        ]
        text, count = fetcher.scrub(" | ".join(samples), False)
        self.assertEqual((text, count), (" | ".join(["[REDACTED]"] * 6), 6))
        open_key = "hi -----BEGIN PRIVATE KEY-----\nabc"
        self.assertEqual(fetcher.scrub(open_key, True), ("hi [REDACTED]", 1))
        self.assertEqual(fetcher.scrub(open_key, False), (open_key, 0))
        self.assertEqual(fetcher.scrub("sk-short", False), ("sk-short", 0))


class Reports(Case):
    def setUp(self):
        super().setUp()
        base = self.serve(a=f"Intro.\n{FACT}\nKey sk-ant-abcdefgh1 leaked here.\n")
        self.ln = self.line()
        self.job = self.task(self.ln)
        self.src = self.fetch(self.job, f"{base}/a")
        self.sid = self.src["source_id"]
        self.base = base

    def refuse(self, report, says=""):
        return self.refused("report", "submit", self.job, self.file(report), says=says)

    def test_quote_rules(self):
        self.refuse(self.report(sourced(self.sid, FACT.replace("1.2", "1.3"))), "verbatim")
        self.refuse(self.report(sourced(self.sid, FACT.lower())), "verbatim")
        self.refuse(self.report(sourced(self.sid, "Widget   \n  def")), "12")
        self.refuse(self.report(sourced(self.sid, "Key [REDACTED] leaked here.")), "REDACTED")
        self.refuse(self.report(sourced("src_nope")), "belong")
        self.refuse(self.report({**sourced(self.sid), "read_date": "2026-02-30"}), "read_date")
        self.refuse(self.report({**sourced(self.sid), "read_date": "20260201"}), "read_date")
        self.submit(self.job, self.report(sourced(self.sid, "Intro. Widget\tdefect   rate fell")))

    def test_source_must_belong_to_task(self):
        other = self.task(self.ln)
        self.refused("report", "submit", other, self.file(self.report(sourced(self.sid))), says="belong")

    def test_tampered_or_missing_copy(self):
        with open(self.src["file_path"], "a") as handle:
            handle.write(" ")
        self.refuse(self.report(sourced(self.sid)), "sha256")
        os.unlink(self.src["file_path"])
        self.refuse(self.report(sourced(self.sid)), "cannot be read")

    def test_schema(self):
        good = self.report()
        for key in good:
            with self.subTest(missing=key):
                self.refuse({k: v for k, v in good.items() if k != key})
        for bad in (
            {"answer": " "}, {"findings": []}, {"findings": [guess(), guess()]}, {"confidence": "sure"},
            {"not_found": [1]}, {"findings": [{**guess(), "load_bearing": 1}]},
            {"findings": [{**guess(), "mark": "fact"}]}, {"findings": ["x"]}, {"answer": "\ud800"},
        ):
            with self.subTest(bad=bad):
                self.refuse(self.report(**bad))
        for text in ("{", "[]", '{"a": NaN}', "[" * 100000):
            self.refuse(text)
        self.refused("report", "submit", self.job, self.tmp / "missing.json")

    def test_derivation_graph(self):
        self.refuse(self.report(derived("D1", "D1")), "itself")
        self.refuse(self.report(derived("D1", "X")), "unknown")
        self.refuse(self.report(derived("D1", "D2"), derived("D2", "D1")), "cycle")
        self.refuse(self.report(guess(), {**derived("D1", "G1"), "derivation": ""}))
        self.refuse(self.report({**derived("D1"), "derived_from": []}))
        chain = [guess("N0")] + [derived(f"N{n}", f"N{n - 1}") for n in range(1, 3000)]
        self.submit(self.job, self.report(*chain))

    def test_author_and_resubmission(self):
        anonymous = self.ok("task", "create", "--line", self.ln, "--question", "q", "--decision-for", "d")["task_id"]
        self.refused("report", "submit", anonymous, self.file(self.report()), "--author", " ", says="author")
        report = self.report(guess(load_bearing=True))
        out = self.ok("report", "submit", self.job, self.file(report), "--author", "zed", "--no-changed")
        self.assertEqual((out["author"], out["changed"]), ("zed", False))
        self.assertIn("# Q?", Path(out["report_path"]).read_text())
        self.refuse(report, "already")
        returned = self.file(self.review(report, "not_supported"))
        self.ok("review", "submit", self.job, "--reviewer", "bob", returned)
        self.submit(self.job, report)
        self.ok("review", "submit", self.job, "--reviewer", "bob", self.file(self.review(report)))
        self.refuse(report, "closed")
        self.assertEqual(
            [r["status"] for r in self.ok("task", "show", self.job)["reports"]], ["returned", "approved"]
        )

    def test_failed_file_write_rolls_back(self):
        with mock.patch("crosscheck.store.os.replace", side_effect=OSError("disk full")):
            self.refuse(self.report(), "disk full")


if __name__ == "__main__":
    unittest.main()
