import hashlib
import ipaddress
import os
import socket
import unittest
from pathlib import Path
from unittest import mock

from _support import DOC, CliTestCase, FixtureServer
from crosscheck import fetcher
from crosscheck.scrub import scrub

ROUTES = {
    "/doc": (200, {}, DOC.encode()),
    "/long": (200, {}, b"A" * 300),
    "/exact": (200, {}, b"B" * 200),
    "/short-body": (200, {"Content-Length": "50"}, b"only this"),
    "/latin": (200, {}, b"caf\xe9 <b>bold</b>\r\nend"),
    "/to-doc": (302, {"Location": "/doc"}, b""),
    "/to-private": (302, {"Location": "http://169.254.169.254/latest/meta-data"}, b""),
    "/to-file": (301, {"Location": "file:///etc/passwd"}, b""),
    "/no-location": (302, {}, b""),
    "/loop": (302, {"Location": "/loop"}, b""),
    "/304": (304, {}, b""),
    "/300": (300, {"Location": "/doc"}, b""),
    "/500": (500, {}, b"boom"),
    **{f"/hop{n}": (307, {"Location": f"/hop{n - 1}"}, b"") for n in range(1, 7)},
    "/hop0": (200, {}, b"arrived"),
    **{f"/r{code}": (code, {"Location": "/doc"}, b"") for code in (301, 302, 303, 307, 308)},
}


def address_info(*addresses):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 80)) for a in addresses]


class FetchTests(CliTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = FixtureServer(ROUTES)
        cls.addClassCleanup(cls.server.close)

    def setUp(self):
        super().setUp()
        self.task_id = self.new_task()

    def get(self, path, *extra):
        return self.ok("fetch", self.task_id, self.server.base + path, "--allow-loopback", *extra)

    def get_refused(self, path):
        return self.refused("fetch", self.task_id, self.server.base + path, "--allow-loopback")

    def test_saved_copy_is_scrubbed_hashed_and_listed(self):
        result = self.get("/doc", "--now", "2026-01-02T03:04:05Z")
        saved = Path(result["file_path"]).read_bytes()
        self.assertEqual(result["file_path"],
                         str(self.root / "sources" / f"{result['source_id']}.txt"))
        self.assertEqual(saved.decode(), DOC.replace("sk-ant-secretvalue12345", "[REDACTED]"))
        self.assertEqual(result["sha256"], hashlib.sha256(saved).hexdigest())
        self.assertEqual((result["redactions_count"], result["truncated"]), (1, False))
        del result["task_id"]
        self.assertEqual(self.ok("task", "show", self.task_id)["sources"],
                         [{**result, "fetched_at": "2026-01-02T03:04:05Z"}])

    def test_truncation_boundary(self):
        self.ok("init", "--max-source-bytes", "200")
        exact, long = self.get("/exact"), self.get("/long")
        self.assertFalse(exact["truncated"])
        self.assertEqual(Path(exact["file_path"]).read_text(), "B" * 200)
        self.assertTrue(long["truncated"])
        self.assertEqual(Path(long["file_path"]).read_text(), "A" * 200 + "\n[TRUNCATED]\n")
        self.assertFalse(self.get("/long", "--max-bytes", "300")["truncated"])

    def test_invalid_utf8_is_replaced_and_markup_kept(self):
        saved = Path(self.get("/latin")["file_path"]).read_bytes().decode()
        self.assertEqual(saved, "caf\ufffd <b>bold</b>\r\nend")

    def test_redirects(self):
        for path in ("/to-doc", "/r301", "/r302", "/r303", "/r307", "/r308"):
            with self.subTest(path=path):
                result = self.get(path)
                self.assertEqual(result["url"], self.server.base + path)
                self.assertEqual(result["final_url"], self.server.base + "/doc")
        self.assertEqual(self.get("/hop5")["final_url"], self.server.base + "/hop0")

    def test_plain_failures_do_not_claim_a_blocked_address(self):
        for path in ("/hop6", "/loop", "/no-location", "/300", "/304", "/500", "/missing",
                     "/short-body"):
            with self.subTest(path=path):
                self.assertNotIn("blocked_address", self.get_refused(path))
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{unused.getsockname()[1]}/"
            self.assertNotIn("blocked_address",
                             self.refused("fetch", self.task_id, url, "--allow-loopback"))
        for url in ("http://", "http://[bad/", "http://127.0.0.1:port/"):
            self.assertNotIn("blocked_address", self.refused("fetch", self.task_id, url))

    def test_redirects_are_revalidated(self):
        self.assertIn("blocked_address", self.get_refused("/to-private"))
        self.assertIn("blocked_address", self.get_refused("/to-file"))

    def test_forbidden_urls_without_the_flag(self):
        for url in (
            self.server.base + "/doc", "http://localhost/", "http://[::1]/",
            "http://10.0.0.1/", "http://169.254.169.254/", "http://[::ffff:127.0.0.1]/",
            "http://[::ffff:169.254.169.254]/", "file:///etc/passwd", "ftp://example.com/",
            "gopher://example.com/", "//10.0.0.1/", "relative",
        ):
            with self.subTest(url=url):
                self.assertIn("blocked_address", self.refused("fetch", self.task_id, url))

    def test_the_flag_opens_loopback_only(self):
        for url in ("http://10.0.0.1/", "http://0.0.0.0/", "http://169.254.169.254/",
                    "http://[::ffff:10.0.0.1]/", "file:///etc/passwd"):
            with self.subTest(url=url):
                self.assertIn("blocked_address",
                              self.refused("fetch", self.task_id, url, "--allow-loopback"))

    def test_localhost_and_mapped_loopback_reach_the_fixture(self):
        for host in ("localhost", "[::ffff:127.0.0.1]"):
            url = f"http://{host}:{self.server.port}/doc"
            self.assertEqual(
                self.ok("fetch", self.task_id, url, "--allow-loopback")["redactions_count"], 1)

    def test_environment_proxies_are_ignored(self):
        proxy = "http://127.0.0.1:1"
        names = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
        env = {name: proxy for name in names} | {name.lower(): proxy for name in names}
        with mock.patch.dict(os.environ, env):
            self.get("/doc")

    def test_literals_never_reach_the_resolver(self):
        with mock.patch("socket.getaddrinfo", side_effect=AssertionError("resolver used")):
            self.get("/doc")
            self.refused("fetch", self.task_id, "http://10.0.0.1/")

    def test_hostname_resolves_once_and_is_refused_if_any_address_is_bad(self):
        with mock.patch("socket.getaddrinfo",
                        return_value=address_info("8.8.8.8", "10.0.0.1")) as lookup:
            self.assertIn("blocked_address",
                          self.refused("fetch", self.task_id, "http://mixed.test/"))
            self.assertEqual(lookup.call_count, 1)
        with mock.patch("socket.getaddrinfo", return_value=address_info("127.0.0.1")) as lookup:
            self.ok("fetch", self.task_id, f"http://named.test:{self.server.port}/doc",
                    "--allow-loopback")
            self.assertEqual(lookup.call_count, 1)
        self.assertEqual(self.server.requests[-1][1]["Host"], f"named.test:{self.server.port}")

    def test_resolver_failure_is_a_plain_failure(self):
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("offline")):
            self.assertNotIn("blocked_address",
                             self.refused("fetch", self.task_id, "http://nowhere.test/"))

    def test_credentials_are_refused_and_fragments_dropped(self):
        url = self.server.base.replace("http://", "http://user:pw@") + "/doc"
        self.refused("fetch", self.task_id, url, "--allow-loopback")
        self.assertEqual(self.get("/doc#part")["final_url"], self.server.base + "/doc")

    def test_line_closed_during_download_saves_nothing(self):
        real_fetch = fetcher.fetch

        def closing_fetch(*args, **kwargs):
            response = real_fetch(*args, **kwargs)
            self.ok("line", "close", self.line_id)
            return response

        with mock.patch("crosscheck.fetcher.fetch", closing_fetch):
            code, out, _ = self.invoke("fetch", self.task_id, self.server.base + "/doc",
                                       "--allow-loopback")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(list((self.root / "sources").iterdir()), [])


class AddressPolicyTests(unittest.TestCase):
    def test_forbidden_ranges(self):
        for text in (
            "127.0.0.1", "127.9.9.9", "::1", "10.0.0.1", "172.16.0.1", "172.31.255.255",
            "192.168.1.1", "fc00::1", "fd12::1", "100.64.0.1", "100.127.255.255",
            "169.254.169.254", "fe80::1", "0.0.0.0", "::", "224.0.0.1", "ff02::1", "240.0.0.1",
            "255.255.255.255", "::ffff:127.0.0.1", "::ffff:100.64.0.1", "::ffff:10.0.0.1",
            "2002:7f00:1::", "2002:a00:1::", "64:ff9b::a00:1", "fec0::1",
        ):
            with self.subTest(address=text):
                self.assertFalse(fetcher.is_allowed(ipaddress.ip_address(text), False))

    def test_public_addresses(self):
        for text in ("8.8.8.8", "100.63.255.255", "100.128.0.1", "172.32.0.1",
                     "2606:4700::1111", "::ffff:8.8.8.8"):
            with self.subTest(address=text):
                self.assertTrue(fetcher.is_allowed(ipaddress.ip_address(text), False))


class ScrubTests(unittest.TestCase):
    def test_each_pattern(self):
        for secret in (
            "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
            "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----",
            "sk-ant-abcd_123", "sk-" + "a" * 16, "ghp_" + "b" * 16, "AKIA" + "C" * 16,
            "Bearer abc.def-ghi/jkl",
        ):
            with self.subTest(secret=secret):
                self.assertEqual(scrub(f"x {secret} y", truncated=False), ("x [REDACTED] y", 1))

    def test_counts_every_match_once(self):
        text = "sk-ant-aaaaaaaaaaaaaaaaaaaa Bearer sk-aaaaaaaaaaaaaaaaaaaa AKIA" + "0" * 16
        self.assertEqual(scrub(text, truncated=False),
                         ("[REDACTED] Bearer [REDACTED] [REDACTED]", 3))

    def test_cut_off_private_key(self):
        text = ("-----BEGIN PRIVATE KEY-----a-----END PRIVATE KEY----- mid "
                "-----BEGIN EC PRIVATE KEY-----\nsecret")
        self.assertEqual(scrub(text, truncated=True), ("[REDACTED] mid [REDACTED]", 2))
        self.assertEqual(scrub(text, truncated=False)[1], 1)

    def test_ordinary_text_is_untouched(self):
        text = "sk-short ghp_short Bearer token AKIA123"
        self.assertEqual(scrub(text, truncated=False), (text, 0))


if __name__ == "__main__":
    unittest.main()
