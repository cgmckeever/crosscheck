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


CHARTER = {
    "goal": "G", "in_scope": ["output"], "out_of_scope": [],
    "follow_up_rules": [{"id": "R1", "when": "A gap remains", "action": "follow_up"},
                        {"id": "R2", "when": "A new topic", "action": "fork_line"}],
    "finished_when": "Answered", "must_escalate": [],
    "max_rounds": 5, "max_open_questions": 3, "max_output_tokens": 1000,
}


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


def sourced(finding_id, source_id, load_bearing=True):
    return {"id": finding_id, "claim": f"Claim {finding_id}", "mark": "sourced",
            "load_bearing": load_bearing, "source_id": source_id,
            "read_date": "2026-12-29", "quote": QUOTE}


def guess(finding_id, load_bearing=False):
    return {"id": finding_id, "claim": f"Claim {finding_id}", "mark": "guess",
            "load_bearing": load_bearing}


def derived(finding_id, *parents, load_bearing=False):
    return {"id": finding_id, "claim": f"Claim {finding_id}", "mark": "derived",
            "load_bearing": load_bearing, "derived_from": list(parents), "derivation": "So."}


class PipelineTestCase(CliTestCase):
    """An open line, plus shortcuts through fetch, report and review.

    /a and /mirror serve identical bytes; /to-c redirects to /c; /b, /c and /d
    are distinct documents. Every document contains QUOTE.
    """

    @classmethod
    def setUpClass(cls):
        routes = {f"/{name}": (200, {}, f"{name}: {DOC}".encode()) for name in "abcd"}
        routes["/mirror"] = routes["/a"]
        routes["/to-c"] = (302, {"Location": "/c"}, b"")
        cls.routes = routes
        cls.server = FixtureServer(routes)
        cls.addClassCleanup(cls.server.close)

    def setUp(self):
        super().setUp()
        self.ok("init")
        self.line_id = self.new_line()

    def new_line(self):
        return self.ok("line", "create", "--title", "T", "--goal", "G")["line_id"]

    def task(self, author="alice", line_id=None):
        return self.ok("task", "create", "--line", line_id or self.line_id, "--question", "Q?",
                       "--decision-for", "D", "--author", author)["task_id"]

    def source(self, task_id, path="/a"):
        url = self.server.base + path
        return self.ok("fetch", task_id, url, "--allow-loopback")["source_id"]

    def submit(self, task_id, findings, next_task="none needed"):
        report = {"question": "Q?", "answer": "A.", "findings": findings, "confidence": "low",
                  "confidence_why": "Test", "not_found": [], "next_task": next_task}
        return self.ok("report", "submit", task_id, self.write_json(report))["report_id"]

    @staticmethod
    def review_body(verdicts, **changes):
        checks = [{"finding_id": k, "verdict": v, "note": ""} for k, v in verdicts.items()]
        return {"checks": checks, "counter_search_note": "Searched.", "overall_note": "",
                **changes}

    def review(self, task_id, verdicts, reviewer="bob", **changes):
        path = self.write_json(self.review_body(verdicts, **changes), "review.json")
        return self.ok("review", "submit", task_id, "--reviewer", reviewer, path)

    def approved(self, findings=None, author="alice", line_id=None, next_task="none needed",
                 **changes):
        """Submit and approve a report in which every finding holds."""
        task_id = self.task(author, line_id)
        findings = findings or [guess("G")]
        report_id = self.submit(task_id, findings, next_task)
        self.last_review = self.review(task_id, {f["id"]: "holds" for f in findings}, **changes)
        self.assertEqual(self.last_review["report_status"], "approved")
        return report_id

    def charter(self, line_id=None, **changes):
        """Set and approve a charter with rules R1 (follow_up) and R2 (fork_line)."""
        line_id = line_id or self.line_id
        path = self.write_json({**CHARTER, **changes}, "charter.json")
        if self.ok("charter", "set", line_id, path)["status"] != "active":
            self.ok("charter", "approve", line_id)

    def sql(self, statement, *values):
        from crosscheck.store import Store

        with Store.open(self.root) as store:
            return [dict(row) for row in store.conn.execute(statement, values)]
