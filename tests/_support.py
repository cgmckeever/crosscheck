"""Shared helpers: an isolated data directory and a loopback fixture server."""

import contextlib
import http.server
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from crosscheck.cli import main

DOC = (
    "Quarterly energy report:\n"
    "Solar output rose by 18 percent in Q3 2026 across all plants.\n"
    "Leaked key sk-ant-secretvalue12345 should be redacted.\n"
)
QUOTE = "Solar output rose by 18 percent in Q3 2026"


class CliTestCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="crosscheck-test-")
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.root = self.temp / "data"
        env = {k: v for k, v in os.environ.items() if not k.startswith("CROSSCHECK_")}
        env["CROSSCHECK_ROOT"] = str(self.root)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main([str(arg) for arg in args])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args):
        code, out, err = self.invoke("--json", *args)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def refused(self, *args, code=1):
        before = self.snapshot()
        actual, out, err = self.invoke("--json", *args)
        self.assertEqual(actual, code, err)
        self.assertEqual(out, "")
        self.assertNotEqual(err.strip(), "")
        self.assertEqual(self.snapshot(), before, "a refusal changed stored state")
        return err

    def snapshot(self):
        """Everything observable: saved files plus every database row."""
        if not self.root.exists():
            return None
        files = {
            str(p): p.read_bytes()
            for p in self.root.rglob("*") if p.is_file() and "crosscheck.db" not in p.name
        }
        from crosscheck.store import Store

        with Store.open(self.root) as store:
            return files, list(store.conn.iterdump())

    def write_json(self, value, name="report.json"):
        path = self.temp / name
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    def new_task(self, author="alice"):
        self.ok("init")
        self.line_id = self.ok("line", "create", "--title", "T", "--goal", "G")["line_id"]
        extra = ["--author", author] if author else []
        return self.ok("task", "create", "--line", self.line_id, "--question", "Q?",
                       "--decision-for", "D", *extra)["task_id"]


class FixtureServer:
    """Serves `routes`: path -> (status, headers, body). Records request headers."""

    def __init__(self, routes):
        self.requests = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                status, headers, body = routes.get(self.path, (404, {}, b""))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
