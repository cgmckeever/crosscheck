import hashlib
import ipaddress
import socket
import unittest
from pathlib import Path
from unittest import mock

from crosscheck import fetcher
from crosscheck.validate import Refusal

from helpers import CLITest, FixtureServer

KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"


def redirect(location, status=302):
    return (status, {"Location": location} if location else {}, b"")


class AddressTest(unittest.TestCase):
    FORBIDDEN = """127.0.0.1 127.9.9.9 ::1 10.0.0.1 172.16.0.1 172.31.255.255 192.168.1.1 fc00::1
        fd12::1 100.64.0.1 100.127.255.255 169.254.169.254 fe80::1 0.0.0.0 :: 224.0.0.1 ff02::1
        240.0.0.1 255.255.255.255 ::ffff:127.0.0.1 ::ffff:10.0.0.1 ::ffff:169.254.169.254
        ::ffff:100.64.0.1 2002:7f00:1:: 64:ff9b::a9fe:a9fe ::127.0.0.1 fec0::1""".split()

    def test_forbidden_ranges(self):
        for address in self.FORBIDDEN:
            with self.subTest(address):
                self.assertTrue(fetcher.is_forbidden(ipaddress.ip_address(address)))

    def test_public_addresses_allowed(self):
        for address in ("8.8.8.8", "93.184.216.34", "2606:4700:4700::1111", "::ffff:8.8.8.8"):
            with self.subTest(address):
                self.assertFalse(fetcher.is_forbidden(ipaddress.ip_address(address)))

    def test_allow_loopback_only_opens_loopback(self):
        for address in self.FORBIDDEN:
            ip = ipaddress.ip_address(address)
            if address in ("127.0.0.1", "127.9.9.9", "::1", "::ffff:127.0.0.1", "2002:7f00:1::"):
                self.assertFalse(fetcher.is_forbidden(ip, allow_loopback=True), address)
            else:
                self.assertTrue(fetcher.is_forbidden(ip, allow_loopback=True), address)

    def test_one_bad_resolved_address_refuses_all(self):
        def info(address):
            return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 80))
        with mock.patch("socket.getaddrinfo", return_value=[info("8.8.8.8"), info("10.0.0.5")]):
            with self.assertRaisesRegex(Refusal, "blocked_address"):
                fetcher.resolve("mixed.example", 80)
        with mock.patch("socket.getaddrinfo", return_value=[info("8.8.8.8"), info("8.8.8.8")]):
            self.assertEqual(fetcher.resolve("fine.example", 80), ["8.8.8.8"])

    def test_literals_never_touch_the_resolver(self):
        with mock.patch("socket.getaddrinfo", side_effect=AssertionError("resolver used")):
            for host in ("10.0.0.1", "::1", "localhost", "a.localhost."):
                with self.assertRaisesRegex(Refusal, "blocked_address"):
                    fetcher.resolve(host, 80)


class ScrubTest(unittest.TestCase):
    def test_each_pattern(self):
        for secret in (KEY, "sk-ant-abcdefgh", "sk-abcdefghijklmnop", "ghp_abcdefghijklmnop",
                       "AKIAABCDEFGHIJKLMNOP", "Bearer abcdefghijkl"):
            with self.subTest(secret):
                self.assertEqual(fetcher.scrub(f"x {secret} y"), ("x [REDACTED] y", 1))

    def test_bearer_wrapping_a_key_is_counted_once(self):
        self.assertEqual(fetcher.scrub("Bearer sk-ant-abcdefgh1234"), ("Bearer [REDACTED]", 1))

    def test_unmatched_private_key(self):
        text = f"{KEY} mid -----BEGIN PRIVATE KEY-----\nMIIzzz"
        self.assertEqual(fetcher.scrub(text, truncated=True), ("[REDACTED] mid [REDACTED]", 2))
        self.assertIn("MIIzzz", fetcher.scrub(text, truncated=False)[0])


class FetchTest(CLITest):
    def setUp(self):
        super().setUp()
        self.web = FixtureServer({
            "/doc": b"<p>Hello   world</p>\r\nkey sk-ant-abcdefgh99\n",
            "/exact": b"x" * 100, "/over": b"x" * 101,
            "/key": b"start\n" + KEY.encode()[:45],
            "/bad-utf8": b"caf\xe9 is open",
            "/meta": redirect("http://169.254.169.254/latest"),
            "/file": redirect("file:///etc/passwd"),
            "/mapped": redirect("http://[::ffff:10.0.0.1]/"),
            "/no-location": redirect(None), "/300": redirect("/doc", 300),
            "/304": redirect("/doc", 304), "/500": (500, {}, b"boom"),
            "/dir/rel": redirect("../doc#part", 307),
            "/short": (200, {"Content-Length": "50"}, b"only this"),
            **{f"/hop{i}": redirect(f"/hop{i - 1}", 301 + i % 3) for i in range(1, 7)},
            "/hop0": b"landed here",
        })
        self.addCleanup(self.web.close)
        self.line_id = self.line()
        self.task_id = self.task(self.line_id)

    def get(self, path, *extra):
        return self.ok("fetch", self.task_id, self.web.url + path, "--allow-loopback", *extra)

    def test_saved_copy_is_raw_scrubbed_and_hash_locked(self):
        out = self.get("/doc")
        data = Path(out["file_path"]).read_bytes()
        self.assertEqual(data, b"<p>Hello   world</p>\r\nkey [REDACTED]\n")
        self.assertEqual(out["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual((out["redactions_count"], out["truncated"]), (1, False))
        shown = self.ok("task", "show", self.task_id)["sources"][0]
        self.assertEqual(shown["sha256"], out["sha256"])
        self.assertEqual(shown["file_path"], out["file_path"])

    def test_truncation_boundary(self):
        self.assertFalse(self.get("/exact", "--max-bytes", 100)["truncated"])
        out = self.get("/over", "--max-bytes", 100)
        self.assertTrue(out["truncated"])
        self.assertEqual(Path(out["file_path"]).read_text(), "x" * 100 + "\n[TRUNCATED]\n")

    def test_truncated_private_key_is_removed(self):
        out = self.get("/key", "--max-bytes", 45)
        self.assertEqual(Path(out["file_path"]).read_text(),
                         "start\n[REDACTED]\n[TRUNCATED]\n")

    def test_invalid_utf8_is_replaced(self):
        self.assertIn("caf\ufffd", Path(self.get("/bad-utf8")["file_path"]).read_text("utf-8"))

    def test_blocked_without_allow_loopback(self):
        port = self.web.url.rsplit(":", 1)[1]
        for url in (self.web.url + "/doc", f"http://localhost:{port}/doc", "http://10.0.0.1/",
                    "http://169.254.169.254/", "http://[::ffff:127.0.0.1]/", "http://[::1]/",
                    "http://2130706433/", "http://0x7f.1/", "https://10.0.0.1/",
                    "file:///etc/passwd", "ftp://example.com/", "gopher://example.com/"):
            with self.subTest(url):
                self.refused("fetch", self.task_id, url, contains="blocked_address")
        self.assertEqual(self.web.hits, [])

    def test_redirect_hops_are_revalidated(self):
        for path in ("/meta", "/file", "/mapped"):
            with self.subTest(path):
                self.refused("fetch", self.task_id, self.web.url + path, "--allow-loopback",
                             contains="blocked_address")

    def test_other_failures_do_not_claim_blocked_address(self):
        for path in ("/no-location", "/300", "/304", "/500", "/missing", "/hop6", "/short"):
            with self.subTest(path):
                err = self.refused("fetch", self.task_id, self.web.url + path, "--allow-loopback")
                self.assertNotIn("blocked_address", err)

    def test_five_redirects_and_relative_location(self):
        self.assertEqual(self.get("/hop5")["final_url"], self.web.url + "/hop0")
        self.assertEqual(self.get("/dir/rel")["final_url"], self.web.url + "/doc")

    def test_localhost_name_works_with_flag(self):
        port = self.web.url.rsplit(":", 1)[1]
        self.ok("fetch", self.task_id, f"http://localhost:{port}/doc", "--allow-loopback")

    def test_environment_proxies_are_ignored(self):
        proxies = {k: "http://127.0.0.1:9" for k in
                   ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "ALL_PROXY", "all_proxy")}
        with mock.patch.dict("os.environ", proxies):
            self.get("/doc")
            self.refused("fetch", self.task_id, "http://10.0.0.1/", contains="blocked_address")

    def test_line_must_be_open(self):
        self.ok("line", "close", self.line_id)
        self.refused("fetch", self.task_id, self.web.url + "/doc", "--allow-loopback")
        self.assertEqual(self.web.hits, [])
