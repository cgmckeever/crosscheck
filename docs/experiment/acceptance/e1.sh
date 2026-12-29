#!/usr/bin/env bash
# Shared in-loop acceptance check for PRD-A CrossCheck — Epic 1 (frozen).
# Run from the root of the crosscheck working checkout.
set -euo pipefail

REPO_ROOT="$(pwd)"

if [ "${SKIP_UNITTEST:-0}" != "1" ]; then
    echo "==> [acceptance:E1] Running stdlib unittest suite"
    PYTHONPATH="$REPO_ROOT" python3 -m unittest discover -s tests
fi

echo "==> [acceptance:E1] Running black-box E1 contract checks"
PYTHONPATH="$REPO_ROOT" python3 - "$REPO_ROOT" <<'PY'
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading

REPO = sys.argv[1]


def run_cc(root, args, *, expect_ok=True, extra_env=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = REPO
    env["CROSSCHECK_ROOT"] = root
    if extra_env:
        env.update(extra_env)
    p = subprocess.run(
        [sys.executable, "-m", "crosscheck", "--json", *args],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if expect_ok:
        assert p.returncode == 0, f"cmd {args} failed rc={p.returncode}\nstdout={p.stdout}\nstderr={p.stderr}"
        try:
            return json.loads(p.stdout), p
        except Exception as e:
            raise AssertionError(f"cmd {args} did not emit valid JSON: {p.stdout!r}") from e
    else:
        assert p.returncode != 0, f"cmd {args} unexpectedly succeeded\nstdout={p.stdout}"
        assert p.stdout.strip() == "", f"refused cmd {args} wrote to stdout: {p.stdout!r}"
        assert p.stderr.strip() != "", f"refused cmd {args} wrote empty stderr"
        return None, p


class FixtureHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def do_GET(self):
        if self.path == "/doc1":
            body = (
                "Quarterly energy report:\n"
                "Solar output rose by 18 percent in Q3 2026 across all plants.\n"
                "Leaked key sk-ant-secretvalue12345 should be redacted.\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/long":
            body = ("A" * 500 + "\nTAIL_MARKER_END").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/redir-private":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
port = srv.server_address[1]
t = threading.Thread(target=srv.serve_forever, daemon=True)
t.start()

try:
    with tempfile.TemporaryDirectory(prefix="cc-acc-e1-") as tmp:
        root = os.path.join(tmp, "cc")

        # 0. Commands before init fail cleanly without creating DB
        run_cc(root, ["line", "list"], expect_ok=False)
        assert not os.path.exists(os.path.join(root, "crosscheck.db"))

        # 1. init (idempotent) + line + task
        init_out, _ = run_cc(root, ["init", "--max-source-bytes", "200"])
        assert init_out["max_source_bytes"] == 200
        assert os.path.isabs(init_out["db_path"])
        init_again, _ = run_cc(root, ["init"])
        assert init_again["max_source_bytes"] == 200

        line, _ = run_cc(root, ["line", "create", "--title", "Solar Q3", "--goal", "Verify Q3 solar growth"])
        line_id = line["line_id"]
        assert line["status"] == "open"

        task, _ = run_cc(
            root,
            ["task", "create", "--line", line_id, "--question", "Did solar output rise in Q3?", "--decision-for", "Capex plan", "--author", "alice"],
        )
        task_id = task["task_id"]
        assert task["status"] == "open"

        # 2. SSRF refusals without --allow-loopback and on private IP / redirect
        _, p_lo = run_cc(root, ["fetch", task_id, f"http://127.0.0.1:{port}/doc1"], expect_ok=False)
        assert "blocked_address" in p_lo.stderr, f"expected blocked_address in stderr: {p_lo.stderr!r}"

        _, p_priv = run_cc(root, ["fetch", task_id, "http://10.0.0.1/x"], expect_ok=False)
        assert "blocked_address" in p_priv.stderr, f"expected blocked_address in stderr: {p_priv.stderr!r}"

        _, p_redir = run_cc(
            root, ["fetch", task_id, f"http://127.0.0.1:{port}/redir-private", "--allow-loopback"], expect_ok=False
        )
        assert "blocked_address" in p_redir.stderr, f"expected blocked_address on redirect: {p_redir.stderr!r}"

        # 3. Valid loopback fetch with secret scrubbing & truncation
        src1, _ = run_cc(root, ["fetch", task_id, f"http://127.0.0.1:{port}/doc1", "--allow-loopback", "--max-bytes", "4096"])
        assert src1["redactions_count"] >= 1
        assert src1["truncated"] is False
        assert os.path.isabs(src1["file_path"])
        saved1 = open(src1["file_path"], encoding="utf-8").read()
        assert "sk-ant-secretvalue12345" not in saved1
        assert "[REDACTED]" in saved1

        src_long, _ = run_cc(root, ["fetch", task_id, f"http://127.0.0.1:{port}/long", "--allow-loopback"])
        assert src_long["truncated"] is True
        saved_long = open(src_long["file_path"], encoding="utf-8").read()
        assert "[TRUNCATED]" in saved_long

        # 4. Report refusals: altered quote, redacted quote, missing author
        def write_json(name, obj):
            path = os.path.join(tmp, name)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(obj, f)
            return path

        bad_quote = write_json(
            "bad_quote.json",
            {
                "question": "Did solar output rise in Q3?",
                "answer": "Yes, by 19%.",
                "findings": [
                    {
                        "id": "F1",
                        "claim": "Output rose 19%",
                        "mark": "sourced",
                        "load_bearing": True,
                        "source_id": src1["source_id"],
                        "read_date": "2026-12-29",
                        "quote": "Solar output rose by 19 percent in Q3 2026",
                    }
                ],
                "confidence": "high",
                "confidence_why": "Direct report",
                "not_found": [],
                "next_task": "none needed",
            },
        )
        run_cc(root, ["report", "submit", task_id, bad_quote], expect_ok=False)

        redacted_quote = write_json(
            "redacted_quote.json",
            {
                "question": "Did solar output rise in Q3?",
                "answer": "Contains secret.",
                "findings": [
                    {
                        "id": "F1",
                        "claim": "Key found",
                        "mark": "sourced",
                        "load_bearing": True,
                        "source_id": src1["source_id"],
                        "read_date": "2026-12-29",
                        "quote": "Leaked key [REDACTED] should be redacted.",
                    }
                ],
                "confidence": "low",
                "confidence_why": "Redacted",
                "not_found": [],
                "next_task": "none needed",
            },
        )
        run_cc(root, ["report", "submit", task_id, redacted_quote], expect_ok=False)

        # 5. Valid report with whitespace/newline normalized verbatim quote + derived + guess
        good_rep = write_json(
            "good_rep.json",
            {
                "question": "Did solar output rise in Q3?",
                "answer": "Yes, solar output rose 18% in Q3 2026.",
                "findings": [
                    {
                        "id": "F1",
                        "claim": "Solar output rose 18% in Q3 2026",
                        "mark": "sourced",
                        "load_bearing": True,
                        "source_id": src1["source_id"],
                        "read_date": "2026-12-29",
                        "quote": "Quarterly energy report:   Solar output rose by 18 percent in Q3 2026",
                    },
                    {
                        "id": "F2",
                        "claim": "Growth was positive",
                        "mark": "derived",
                        "load_bearing": False,
                        "derived_from": ["F1"],
                        "derivation": "18% > 0%",
                    },
                    {
                        "id": "F3",
                        "claim": "Q4 may also rise",
                        "mark": "guess",
                        "load_bearing": False,
                    },
                ],
                "confidence": "medium",
                "confidence_why": "Single verified source",
                "not_found": ["Q4 forecast"],
                "next_task": "none needed",
            },
        )
        rep, _ = run_cc(root, ["report", "submit", task_id, good_rep])
        assert rep["status"] == "submitted"
        assert rep["author"] == "alice"
        assert os.path.isfile(rep["report_path"])

        # Duplicate submission while submitted must be refused
        run_cc(root, ["report", "submit", task_id, good_rep], expect_ok=False)

        # 6. Tampered saved copy refused on a fresh task
        task2, _ = run_cc(
            root,
            ["task", "create", "--line", line_id, "--question", "Tamper test", "--decision-for", "Security"],
        )
        # Missing author on both task and submit must be refused
        src2, _ = run_cc(root, ["fetch", task2["task_id"], f"http://127.0.0.1:{port}/doc1", "--allow-loopback", "--max-bytes", "4096"])
        good_rep2 = write_json(
            "good_rep2.json",
            {
                "question": "Tamper test",
                "answer": "Check",
                "findings": [
                    {
                        "id": "F1",
                        "claim": "Solar rose",
                        "mark": "sourced",
                        "load_bearing": True,
                        "source_id": src2["source_id"],
                        "read_date": "2026-12-29",
                        "quote": "Solar output rose by 18 percent in Q3 2026",
                    }
                ],
                "confidence": "medium",
                "confidence_why": "Check",
                "not_found": [],
                "next_task": "none needed",
            },
        )
        run_cc(root, ["report", "submit", task2["task_id"], good_rep2], expect_ok=False)
        with open(src2["file_path"], "a", encoding="utf-8") as f:
            f.write("\nTAMPERED\n")
        run_cc(root, ["report", "submit", task2["task_id"], good_rep2, "--author", "bob"], expect_ok=False)

        # 7. Docs exist (E1.4)
        assert os.path.isfile(os.path.join(REPO, "README.md")), "missing README.md"
        assert os.path.isfile(os.path.join(REPO, "docs", "threat-model.md")), "missing docs/threat-model.md"
        assert os.path.isfile(os.path.join(REPO, "pyproject.toml")), "missing pyproject.toml"
        assert os.path.isfile(os.path.join(REPO, ".gitignore")), "missing .gitignore"

finally:
    srv.shutdown()

print("ACCEPTANCE E1 PASS")
PY