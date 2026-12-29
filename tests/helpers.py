"""Shared test harness: in-process CLI calls and an IPv4 loopback fixture server."""

import contextlib
import http.server
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from crosscheck.cli import main

REPO = Path(__file__).resolve().parent.parent


class CLITest(unittest.TestCase):
    """Each test gets its own initialized data directory and clean environment."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="cc-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "data"
        clean = {k: v for k, v in os.environ.items() if not k.startswith("CROSSCHECK_")}
        patch = mock.patch.dict(os.environ, clean, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.files = 0
        self.ok("init")

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(["--root", str(self.root), "--json", *map(str, args)])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args):
        code, out, err = self.call(*args)
        self.assertEqual(code, 0, f"{args}: {err}")
        return json.loads(out)

    def refused(self, *args, contains="", code=1):
        """The command must refuse cleanly: no stdout, no row or file changes."""
        before = self.snapshot()
        got, out, err = self.call(*args)
        self.assertEqual(got, code, f"{args}: {out}{err}")
        self.assertEqual(out, "")
        self.assertIn(contains, err)
        self.assertTrue(err.strip())
        self.assertEqual(self.snapshot(), before, "a refusal changed state")
        return err

    def snapshot(self):
        with contextlib.closing(sqlite3.connect(self.root / "crosscheck.db")) as db:
            rows = list(db.iterdump())
        files = {str(p): p.read_bytes() for d in ("sources", "reports")
                 for p in (self.root / d).iterdir()}
        return rows, files

    def sql(self, query, *params):
        with contextlib.closing(sqlite3.connect(self.root / "crosscheck.db")) as db:
            return db.execute(query, params).fetchall()

    def file(self, obj):
        self.files += 1
        path = self.tmp / f"input-{self.files}.json"
        path.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
        return path

    # -- shortcuts -------------------------------------------------------
    def line(self, title="Line", goal="Goal"):
        return self.ok("line", "create", "--title", title, "--goal", goal)["line_id"]

    def task(self, line_id, author="alice"):
        extra = ["--author", author] if author else []
        return self.ok("task", "create", "--line", line_id, "--question", "Q?",
                       "--decision-for", "D", *extra)["task_id"]

    def submit(self, task_id, body, *extra):
        return self.ok("report", "submit", task_id, self.file(body), *extra)["report_id"]

    def review(self, task_id, body, reviewer="bob", *extra):
        return self.ok("review", "submit", task_id, "--reviewer", reviewer, self.file(body), *extra)

    def approved(self, line_id, body=None, author="alice", contradicts=None):
        """Create, submit and approve one report. Returns its report_id."""
        body = body or report(guess("G"))
        task_id = self.task(line_id, author)
        report_id = self.submit(task_id, body)
        rev = review(*[(f["id"], "holds") for f in body["findings"]])
        if contradicts:
            rev["contradicts_reports"] = contradicts
        self.assertEqual(self.review(task_id, rev)["report_status"], "approved")
        return report_id

    def line_status(self, line_id):
        return next(r["status"] for r in self.ok("line", "list")["lines"]
                    if r["line_id"] == line_id)


def guess(fid, load_bearing=False):
    return {"id": fid, "claim": f"claim {fid}", "mark": "guess", "load_bearing": load_bearing}


def derived(fid, *inputs, load_bearing=False):
    return {"id": fid, "claim": f"claim {fid}", "mark": "derived", "load_bearing": load_bearing,
            "derived_from": list(inputs), "derivation": "because"}


def sourced(fid, source_id, quote, load_bearing=True):
    return {"id": fid, "claim": f"claim {fid}", "mark": "sourced", "load_bearing": load_bearing,
            "source_id": source_id, "read_date": "2026-12-29", "quote": quote}


def report(*findings, next_task="none needed", **changes):
    return {"question": "Q?", "answer": "A.", "findings": list(findings), "confidence": "low",
            "confidence_why": "why", "not_found": [], "next_task": next_task, **changes}


def review(*verdicts, **changes):
    return {"checks": [{"finding_id": f, "verdict": v, "note": "n"} for f, v in verdicts],
            "counter_search_note": "looked", "overall_note": "", **changes}


class FixtureServer:
    """Loopback server. pages maps path -> bytes, (status, headers, bytes) or callable."""

    def __init__(self, pages):
        self.pages, self.hits = pages, []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.hits.append(self.path)
                page = outer.pages.get(self.path, (404, {}, b"nope"))
                if isinstance(page, bytes):
                    page = (200, {}, page)
                status, headers, body = page
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
