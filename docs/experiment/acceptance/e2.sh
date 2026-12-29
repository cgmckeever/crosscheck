#!/usr/bin/env bash
# Shared in-loop acceptance check for PRD-A CrossCheck — Epic 2 (frozen).
# Run from the root of the crosscheck working checkout.
set -euo pipefail

REPO_ROOT="$(pwd)"

if [ "${SKIP_UNITTEST:-0}" != "1" ]; then
    echo "==> [acceptance:E2] Running stdlib unittest suite"
    PYTHONPATH="$REPO_ROOT" python3 -m unittest discover -s tests
fi

echo "==> [acceptance:E2] Running black-box E2 contract checks"
PYTHONPATH="$REPO_ROOT" python3 - "$REPO_ROOT" <<'PY'
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading

REPO = sys.argv[1]


def run_cc(root, args, *, expect_ok=True):
    env = os.environ.copy()
    env["PYTHONPATH"] = REPO
    env["CROSSCHECK_ROOT"] = root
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
        return json.loads(p.stdout)
    assert p.returncode != 0, f"cmd {args} unexpectedly succeeded\nstdout={p.stdout}"
    assert p.stdout.strip() == "", f"refused cmd {args} wrote stdout: {p.stdout!r}"
    return None


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def do_GET(self):
        if self.path in ("/src-a", "/mirror-a"):
            body = b"Shared fact alpha: widget defect rate fell to 1.2 percent in 2026.\n"
        elif self.path == "/src-b":
            body = b"Independent lab report: widget defect rate measured at 1.2 percent in 2026.\n"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(body)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

try:
    with tempfile.TemporaryDirectory(prefix="cc-acc-e2-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        line_id = run_cc(root, ["line", "create", "--title", "Defects", "--goal", "Measure defect rate"])["line_id"]

        def wj(name, obj):
            p = os.path.join(tmp, name)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(obj, f)
            return p

        # Task 1: sourced + guess + derived-from-guess (laundering test)
        t1 = run_cc(root, ["task", "create", "--line", line_id, "--question", "Q1", "--decision-for", "QA", "--author", "alice"])["task_id"]
        s1 = run_cc(root, ["fetch", t1, f"http://127.0.0.1:{port}/src-a", "--allow-loopback"])["source_id"]
        r1 = run_cc(
            root,
            [
                "report",
                "submit",
                t1,
                wj(
                    "r1.json",
                    {
                        "question": "Q1",
                        "answer": "Defect rate fell to 1.2%.",
                        "findings": [
                            {
                                "id": "F1",
                                "claim": "Defect rate is 1.2%",
                                "mark": "sourced",
                                "load_bearing": True,
                                "source_id": s1,
                                "read_date": "2026-12-29",
                                "quote": "widget defect rate fell to 1.2 percent in 2026.",
                            },
                            {"id": "G1", "claim": "Factory B will hit 0.5%", "mark": "guess", "load_bearing": False},
                            {
                                "id": "D1",
                                "claim": "Factory B beats target",
                                "mark": "derived",
                                "load_bearing": False,
                                "derived_from": ["G1"],
                                "derivation": "0.5% < 1.0%",
                            },
                        ],
                        "confidence": "medium",
                        "confidence_why": "One source",
                        "not_found": [],
                        "next_task": "Verify with second lab",
                    },
                ),
            ],
        )["report_id"]

        # Never-your-own review refused
        ok_rev = wj(
            "rev1.json",
            {
                "checks": [
                    {"finding_id": "F1", "verdict": "holds", "note": "Matches saved copy"},
                    {"finding_id": "G1", "verdict": "holds", "note": "Marked guess"},
                    {"finding_id": "D1", "verdict": "holds", "note": "Follows from G1"},
                ],
                "counter_search_note": "Checked for higher defect reports",
                "overall_note": "Solid",
            },
        )
        run_cc(root, ["review", "submit", t1, "--reviewer", "ALICE", ok_rev], expect_ok=False)

        # Overstated load-bearing returns report
        ret_rev = wj(
            "rev_ret.json",
            {
                "checks": [{"finding_id": "F1", "verdict": "overstated", "note": "Too broad"}],
                "counter_search_note": "Counter checked",
                "overall_note": "Fix F1",
            },
        )
        rev_ret_out = run_cc(root, ["review", "submit", t1, "--reviewer", "bob", ret_rev])
        assert rev_ret_out["report_status"] == "returned"

        # Resubmit & approve -> opens check-in & emits single_source_warnings
        r1b = run_cc(root, ["report", "submit", t1, os.path.join(tmp, "r1.json")])["report_id"]
        rev1_out = run_cc(root, ["review", "submit", t1, "--reviewer", "bob", ok_rev])
        assert rev1_out["report_status"] == "approved"
        assert "F1" in rev1_out["single_source_warnings"]
        assert rev1_out["checkin_id"] is not None

        # Checkin list & approve work in E2
        ci_list = run_cc(root, ["checkin", "list", "--line", line_id, "--status", "open"])["checkins"]
        assert any(c["checkin_id"] == rev1_out["checkin_id"] and c["kind"] == "decision" for c in ci_list)
        ci_res = run_cc(root, ["checkin", "approve", rev1_out["checkin_id"], "--action", "approve", "--note", "Proceed"])
        assert ci_res["status"] == "resolved"

        # Task 2 cites MIRROR of src-a (different URL, identical SHA256 -> still 1 origin!) + flags contradiction
        t2 = run_cc(root, ["task", "create", "--line", line_id, "--question", "Q2", "--decision-for", "QA", "--author", "carol"])["task_id"]
        s2_mirror = run_cc(root, ["fetch", t2, f"http://127.0.0.1:{port}/mirror-a", "--allow-loopback"])["source_id"]
        r2 = run_cc(
            root,
            [
                "report",
                "submit",
                t2,
                wj(
                    "r2.json",
                    {
                        "question": "Q2",
                        "answer": "Mirrored report says 1.2%.",
                        "findings": [
                            {
                                "id": "F1",
                                "claim": "Defect rate 1.2%",
                                "mark": "sourced",
                                "load_bearing": True,
                                "source_id": s2_mirror,
                                "read_date": "2026-12-29",
                                "quote": "widget defect rate fell to 1.2 percent in 2026.",
                            }
                        ],
                        "confidence": "medium",
                        "confidence_why": "Mirror",
                        "not_found": [],
                        "next_task": "none needed",
                    },
                ),
            ],
        )["report_id"]
        run_cc(
            root,
            [
                "review",
                "submit",
                t2,
                "--reviewer",
                "dave",
                wj(
                    "rev2.json",
                    {
                        "checks": [{"finding_id": "F1", "verdict": "holds", "note": "Matches"}],
                        "counter_search_note": "Checked",
                        "overall_note": "",
                        "contradicts_reports": [r1b],
                    },
                ),
            ],
        )

        # synth due triggered by contradiction_flagged
        due = run_cc(root, ["synth", "due", line_id])
        assert due["due"] is True
        assert "contradiction_flagged" in due["reasons"]

        # Guess laundering via D1 (derived from G1 guess) refused when marked derived!
        run_cc(
            root,
            [
                "synth",
                "submit",
                line_id,
                "--author",
                "eve",
                wj(
                    "bad_synth.json",
                    {
                        "agreements": [
                            {
                                "id": "S1",
                                "claim": "Factory B beats target",
                                "mark": "derived",
                                "refs": [{"report_id": r1b, "finding_id": "D1"}],
                            }
                        ],
                        "contradictions": [],
                        "unknowns": [],
                        "next_task": "none needed",
                    },
                ),
            ],
            expect_ok=False,
        )

        # Valid synthesis: shared-hash mirror across r1b & r2 counts as 1 independent source, D1 kept as guess
        syn = run_cc(
            root,
            [
                "synth",
                "submit",
                line_id,
                "--author",
                "eve",
                wj(
                    "good_synth.json",
                    {
                        "agreements": [
                            {
                                "id": "S1",
                                "claim": "Defect rate 1.2%",
                                "mark": "sourced",
                                "refs": [
                                    {"report_id": r1b, "finding_id": "F1"},
                                    {"report_id": r2, "finding_id": "F1"},
                                ],
                            },
                            {
                                "id": "S2",
                                "claim": "Factory B beats target",
                                "mark": "guess",
                                "refs": [{"report_id": r1b, "finding_id": "D1"}],
                            },
                        ],
                        "contradictions": [],
                        "unknowns": ["Independent lab needed"],
                        "next_task": "none needed",
                    },
                ),
            ],
        )
        assert syn["independent_sources"]["S1"] == 1, f"mirror hash should dedupe to 1, got {syn}"
        assert syn["independent_sources"]["S2"] == 0
        assert syn["independent_author"] is True

        # After synthesis, synth due resets to False
        due_after = run_cc(root, ["synth", "due", line_id])
        assert due_after["due"] is False

        assert os.path.isfile(os.path.join(REPO, "docs", "cli.md")), "missing docs/cli.md"

finally:
    srv.shutdown()

print("ACCEPTANCE E2 PASS")
PY