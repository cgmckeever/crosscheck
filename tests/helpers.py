"""Shared test case: a temporary data folder, an in-process CLI and a loopback web server."""

import contextlib
import http.server
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from crosscheck.cli import main  # noqa: E402

FACT = "Widget defect rate fell to 1.2 percent in 2026."


class Pages(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        status, headers, body = self.server.pages.get(self.path, (404, {}, b"missing"))
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


class Case(unittest.TestCase):
    def setUp(self):
        self.saved_env = dict(os.environ)
        for name in list(os.environ):
            if name.startswith("CROSSCHECK_"):
                del os.environ[name]
        folder = tempfile.TemporaryDirectory(prefix="crosscheck-test-")
        self.addCleanup(folder.cleanup)
        self.addCleanup(self._restore_env)
        self.tmp = Path(folder.name).resolve()
        self.root = self.tmp / "data"
        self.count = 0
        self.ok("init")

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.saved_env)

    # -- CLI
    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(["--root", str(self.root), "--json", *map(str, args)])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args):
        code, out, err = self.call(*args)
        self.assertEqual(code, 0, f"{args}: {err}")
        return json.loads(out)

    def snapshot(self):
        with contextlib.closing(sqlite3.connect(self.root / "crosscheck.db")) as conn:
            rows = list(conn.iterdump())
        files = {str(p): p.read_bytes() for folder in ("sources", "reports") for p in (self.root / folder).iterdir()}
        return rows, files

    def refused(self, *args, code=1, says=""):
        """The command must fail, print nothing on stdout and change nothing."""
        before = self.snapshot()
        got, out, err = self.call(*args)
        self.assertEqual(got, code, f"{args}: {out}{err}")
        self.assertEqual(out, "")
        self.assertTrue(err.strip())
        self.assertIn(says, err)
        self.assertEqual(self.snapshot(), before, "a refusal changed state")
        return err

    def sql(self, query, *args):
        with contextlib.closing(sqlite3.connect(self.root / "crosscheck.db")) as conn:
            return conn.execute(query, args).fetchall()

    def file(self, value):
        self.count += 1
        path = self.tmp / f"input{self.count}.json"
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    # -- web server
    def serve(self, **pages):
        """serve(name=body or (status, headers, body)); returns the base URL."""
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Pages)
        server.pages = {
            f"/{name}": page if isinstance(page, tuple) else (200, {"Content-Type": "text/plain"}, page.encode())
            for name, page in pages.items()
        }
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.server = server
        return f"http://127.0.0.1:{server.server_address[1]}"

    # -- shortcuts
    def line(self, title="Line"):
        return self.ok("line", "create", "--title", title, "--goal", "Find out")["line_id"]

    def task(self, line, author="alice", question="Q?"):
        return self.ok(
            "task", "create", "--line", line, "--question", question, "--decision-for", "D", "--author", author
        )["task_id"]

    def fetch(self, task, url, *extra):
        return self.ok("fetch", task, url, "--allow-loopback", *extra)

    def report(self, *findings, **fields):
        return {
            "question": "Q?",
            "answer": "A.",
            "findings": list(findings) or [guess()],
            "confidence": "low",
            "confidence_why": "Because",
            "not_found": [],
            "next_task": "none needed",
            **fields,
        }

    def review(self, report, verdict="holds", **fields):
        checks = [{"finding_id": f["id"], "verdict": verdict, "note": ""} for f in report["findings"]]
        return {"checks": checks, "counter_search_note": "Looked", "overall_note": "", **fields}

    def submit(self, task, report, *extra):
        return self.ok("report", "submit", task, self.file(report), *extra)["report_id"]

    def approve(self, line, *findings, author="alice", review=None, task=None, extra=(), **fields):
        """Create, submit and approve a report; returns its ID."""
        report = self.report(*findings, **fields)
        task = task or self.task(line, author)
        report_id = self.submit(task, report, "--author", author, *extra)
        out = self.ok("review", "submit", task, "--reviewer", "checker", self.file(self.review(report, **(review or {}))))
        self.assertEqual(out["report_status"], "approved")
        return report_id

    def line_status(self, line):
        return next(row["status"] for row in self.ok("line", "list")["lines"] if row["line_id"] == line)

    def checkins(self, line=None, status="open"):
        return self.ok("checkin", "list", *(["--line", line] if line else []), "--status", status)["checkins"]

    def charter(self, line, **fields):
        doc = {
            "goal": "Find out",
            "in_scope": ["a"],
            "out_of_scope": [],
            "follow_up_rules": [{"id": "R1", "when": "Needed", "action": "follow_up"}],
            "finished_when": "Done",
            "must_escalate": [],
            "max_output_tokens": 10000,
            **fields,
        }
        self.ok("charter", "set", line, self.file(doc))
        self.ok("charter", "approve", line)
        return doc


def sourced(source_id, quote=FACT, fid="F1", load_bearing=True):
    return {
        "id": fid,
        "claim": "Rate fell",
        "mark": "sourced",
        "load_bearing": load_bearing,
        "source_id": source_id,
        "read_date": "2026-12-01",
        "quote": quote,
    }


def guess(fid="G1", load_bearing=False):
    return {"id": fid, "claim": "Maybe", "mark": "guess", "load_bearing": load_bearing}


def derived(fid, *parents):
    return {
        "id": fid,
        "claim": "So",
        "mark": "derived",
        "load_bearing": False,
        "derived_from": list(parents),
        "derivation": "Follows",
    }
