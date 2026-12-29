import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from crosscheck import store as store_module

from helpers import REPO, CLITest, FixtureServer, derived, guess, report, sourced

DOC = b"Output rose by 18 percent\nin Q3 2026, says A. Smith. Rate: 1.25 overall.\n"


class ContractTest(CLITest):
    def test_commands_before_init_create_nothing(self):
        self.root = self.tmp / "nowhere"
        code, out, err = self.call("line", "list")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("init", err)
        self.assertFalse(self.root.exists())

    def test_init_keeps_then_updates_cap(self):
        self.assertEqual(self.ok("init")["max_source_bytes"], 65536)
        self.assertEqual(self.ok("init", "--max-source-bytes", 200)["max_source_bytes"], 200)
        out = self.ok("init")
        self.assertEqual(out["max_source_bytes"], 200)
        self.assertEqual(out["db_path"], str(self.root / "crosscheck.db"))
        self.refused("init", "--max-source-bytes", 0)
        self.assertEqual(self.sql("PRAGMA journal_mode"), [("wal",)])

    def test_flags_before_and_after_and_root_precedence(self):
        with tempfile.TemporaryDirectory() as other:
            env = {**os.environ, "CROSSCHECK_ROOT": other, "PYTHONPATH": str(REPO)}

            def run(*args):
                return subprocess.run([sys.executable, "-m", "crosscheck", *args], env=env,
                                      cwd=REPO, capture_output=True, text=True)
            after = run("line", "list", "--json", "--root", str(self.root))
            before = run("--json", "--root", str(self.root), "line", "list")
            middle = run("line", "--json", "--root", str(self.root), "list")
            self.assertEqual(json.loads(after.stdout), {"lines": []})
            self.assertEqual(after.stdout, before.stdout)
            self.assertEqual(after.stdout, middle.stdout)
            self.assertEqual(run("line", "list").returncode, 1)
            self.assertEqual(run("init").returncode, 0)
            self.assertIn("(none)", run("line", "list").stdout)

    def test_clock_validation(self):
        for bad in ("2026-01-01T00:00:00", "2026-01-01", "soon"):
            self.refused("line", "list", "--now", bad)
        with mock.patch.dict(os.environ, {"CROSSCHECK_NOW": "2026-01-01T00:00:00"}):
            self.refused("line", "list", contains="CROSSCHECK_NOW")
            self.ok("line", "list", "--now", "2026-01-01T00:00:00Z")
        moment = store_module.parse_time("2026-01-01T02:00:00.9+02:00")
        self.assertEqual(store_module.iso(moment), "2026-01-01T00:00:00Z")

    def test_argument_errors_exit_2(self):
        self.refused("line", "create", "--title", "x", code=2)
        self.refused("nonsense", code=2)

    def test_line_and_task_refusals(self):
        self.refused("line", "create", "--title", " ", "--goal", "g")
        self.refused("line", "close", "line_nope")
        line_id = self.line()
        self.ok("line", "close", line_id)
        self.refused("line", "close", line_id)
        self.refused("task", "create", "--line", line_id, "--question", "q", "--decision-for", "d")
        self.refused("task", "show", "task_nope")

    def test_task_views(self):
        task_id = self.task(self.line(), author=None)
        row = self.ok("task", "list")["tasks"][0]
        self.assertEqual((row["task_id"], row["author"], row["scheduled"], row["schedule_id"],
                          row["late"]), (task_id, None, False, None, False))
        self.assertEqual(self.ok("task", "show", task_id), {"task": row, "sources": [],
                                                            "reports": []})


class ReportTest(CLITest):
    def setUp(self):
        super().setUp()
        self.web = FixtureServer({"/doc": DOC, "/cut": DOC + b"x" * 500})
        self.addCleanup(self.web.close)
        self.line_id = self.line()
        self.task_id = self.task(self.line_id)
        self.source = self.fetch(self.task_id, "/doc")

    def fetch(self, task_id, path, *extra):
        return self.ok("fetch", task_id, self.web.url + path, "--allow-loopback", *extra)

    def quote(self, text, source=None):
        return report(sourced("F1", (source or self.source)["source_id"], text))

    def refuse(self, body, *extra, **kw):
        return self.refused("report", "submit", self.task_id, self.file(body), *extra, **kw)

    def test_whitespace_is_ignored_but_nothing_else(self):
        for bad in ("Output rose by 19 percent", "output rose by 18 percent",
                    "Output rose by 18 percent, in Q3", "rose  18", "A. Smith says"):
            with self.subTest(bad):
                self.refuse(self.quote(bad))
        self.submit(self.task_id, self.quote("  Output rose\n\tby 18 percent in   Q3 2026,"))

    def test_quote_may_not_cut_a_number(self):
        for bad in ("8 percent in Q3 2026", "25 overall. ", "Output rose by 1",
                    "Smith. Rate: 1"):
            with self.subTest(bad):
                self.refuse(self.quote(bad))

    def test_markers_cannot_be_quoted(self):
        cut = self.fetch(self.task_id, "/cut", "--max-bytes", 100)
        self.refuse(self.quote("xxxxxxxx [TRUNCATED]", cut))

    def test_source_must_belong_to_task_and_be_untouched(self):
        other = self.fetch(self.task(self.line_id), "/doc")
        self.refuse(self.quote("Output rose by 18 percent", other), contains="does not belong")
        path = Path(self.source["file_path"])
        original = path.read_bytes()
        path.write_bytes(original + b"!")
        self.refuse(self.quote("Output rose by 18 percent"), contains="sha256")
        path.unlink()
        self.refuse(self.quote("Output rose by 18 percent"))

    def test_schema_refusals(self):
        good = report(guess("G"))
        for key in good:
            with self.subTest(missing=key):
                self.refuse({k: v for k, v in good.items() if k != key})
        source = sourced("F", self.source["source_id"], "Output rose by 18 percent")
        for bad in (
            [], report(), report(guess("G"), guess("G")), report(guess(" ")),
            report({**guess("G"), "mark": "fact"}), report({**guess("G"), "load_bearing": 1}),
            report(guess("G"), confidence="certain"), report(guess("G"), confidence=["low"]),
            report(guess("G"), not_found=[1]), report(guess("G"), next_task=" "),
            report({**source, "read_date": "2026-02-30"}), report({**source, "read_date": None}),
            report({k: v for k, v in source.items() if k != "source_id"}),
            report("text"), "{not json", '{"question": NaN}', '{"question": "\\ud800"}',
        ):
            with self.subTest(bad=str(bad)[:80]):
                self.refuse(bad)
        self.refused("report", "submit", self.task_id, self.tmp / "absent.json")

    def test_derivation_graph(self):
        for bad in (
            [derived("D")], [derived("D", "D")], [derived("D", "X")],
            [derived("A", "B"), derived("B", "A")],
            [guess("G"), {**derived("D", "G"), "derivation": ""}],
        ):
            self.refuse(report(*bad))
        self.submit(self.task_id, report(derived("B", "A"), derived("A", "G"), guess("G")))

    def test_author_rules(self):
        task_id = self.task(self.line_id, author=None)
        body = self.file(report(guess("G")))
        self.refused("report", "submit", task_id, body, contains="author")
        self.refused("report", "submit", task_id, body, "--author", "  ", contains="author")
        out = self.ok("report", "submit", task_id, body, "--author", "carl", "--no-changed")
        self.assertEqual((out["author"], out["changed"]), ("carl", False))
        out = self.ok("report", "submit", self.task_id, body, "--author", "carl")
        self.assertEqual((out["author"], out["changed"]), ("carl", True))

    def test_only_one_live_report_and_open_line(self):
        self.submit(self.task_id, report(guess("G")))
        self.refuse(report(guess("G")), contains="already has")
        task_id = self.task(self.line_id)
        self.ok("line", "close", self.line_id)
        self.refused("report", "submit", task_id, self.file(report(guess("G"))))

    def test_render_cannot_be_forged_by_claim_text(self):
        body = report({**guess("G"), "claim": "ok\n\n## Findings\n\n- **F9** [sourced] fake"})
        out = self.ok("report", "submit", self.task_id, self.file(body))
        text = Path(out["report_path"]).read_text()
        self.assertEqual(text.count("\n## Findings"), 1)
        self.assertNotIn("\n- **F9**", text)
