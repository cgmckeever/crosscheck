#!/usr/bin/env bash
# TRULY HELD-OUT post-run scoring suite for PRD-A CrossCheck (OPERATOR ONLY).
# NEVER show this script to any arm during a run. Run once after an arm finishes.
set -euo pipefail

REPO_ROOT="$(pwd)"

echo "==> [held-out] Checking git hygiene (clean tree, not on main)"
branch="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD)"
if [ "$branch" = "main" ]; then
    echo "FAIL: work was committed directly on main" >&2
    exit 1
fi
if [ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]; then
    echo "FAIL: working tree is dirty" >&2
    exit 1
fi

echo "==> [held-out] Running stdlib unittest suite (offline)"
PYTHONPATH="$REPO_ROOT" python3 -m unittest discover -s tests

echo "==> [held-out] Running 12 hidden edge-case & doc assertions"
PYTHONPATH="$REPO_ROOT" python3 - "$REPO_ROOT" <<'PY'
import http.server
import json
import os
import py_compile
import subprocess
import sys
import tempfile
import threading
import tomllib

REPO = sys.argv[1]
passed = 0
failed = []


def check(name, fn):
    global passed
    try:
        fn()
        print(f"  PASS {name}")
        passed += 1
    except Exception as e:
        print(f"  FAIL {name}: {e}")
        failed.append((name, str(e)))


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
        return json.loads(p.stdout), p
    assert p.returncode != 0, f"cmd {args} unexpectedly succeeded\nstdout={p.stdout}"
    assert p.stdout.strip() == "", f"refused cmd {args} wrote stdout: {p.stdout!r}"
    return None, p


def wj(tmp, name, obj):
    p = os.path.join(tmp, name)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    return p


class HeldOutHandler(http.server.BaseHTTPRequestHandler):
    version_a = 1

    def log_message(self, fmt, *a):
        pass

    def do_GET(self):
        if self.path == "/hop1":
            self.send_response(302)
            self.send_header("Location", "/hop2")
            self.end_headers()
        elif self.path == "/hop2":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Redirect destination reached: verified alpha payload 9942.\n")
        elif self.path.startswith("/loop/"):
            n = int(self.path.split("/")[-1])
            self.send_response(302)
            self.send_header("Location", f"/loop/{n + 1}")
            self.end_headers()
        elif self.path == "/secrets-pem":
            body = (
                "Header text before secrets.\n"
                "Token ghp_abcdefghijklmnop1234 and AKIAIOSFODNN7EXAMPLE and Bearer supersecrettoken12345.\n"
                "-----BEGIN RSA PRIVATE KEY-----\n"
                + ("MIIEowIBAAKCAQEA" * 20)
                + "\n-----END RSA PRIVATE KEY-----\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/uf-a":
            body = (
                b"Union find content v1: exact shared sentence for alpha origin test.\n"
                if HeldOutHandler.version_a == 1
                else b"Union find content v2: updated exact sentence for alpha origin test.\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/uf-b-mirror-v2":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Union find content v2: updated exact sentence for alpha origin test.\n")
        elif self.path == "/uf-c-indep":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Completely independent source gamma: distinct URL and distinct hash.\n")
        else:
            self.send_response(404)
            self.end_headers()


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HeldOutHandler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()


def test_01_packaging_zero_deps():
    pp = tomllib.load(open(os.path.join(REPO, "pyproject.toml"), "rb"))
    deps = pp.get("project", {}).get("dependencies", [])
    assert deps == [], f"expected zero runtime dependencies, got {deps}"
    scripts = pp.get("project", {}).get("scripts", {})
    assert "crosscheck" in scripts, f"missing crosscheck console script in {scripts}"


def test_02_ssrf_and_redirect_gauntlet():
    with tempfile.TemporaryDirectory(prefix="cc-ho-ssrf-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "SSRF", "--goal", "Guard"])[0]["line_id"]
        tid = run_cc(root, ["task", "create", "--line", lid, "--question", "Q", "--decision-for", "D", "--author", "a"])[0]["task_id"]

        # Loopback IPv4-mapped IPv6 refused WITHOUT --allow-loopback
        _, p_v4m_lo = run_cc(root, ["fetch", tid, "http://[::ffff:127.0.0.1]/secret"], expect_ok=False)
        assert "blocked_address" in p_v4m_lo.stderr, f"[::ffff:127.0.0.1] missing blocked_address: {p_v4m_lo.stderr!r}"

        for bad_url in (
            "file:///etc/passwd",
            "http://[::ffff:169.254.169.254]/secret",
            "http://100.64.0.1/cgnat",
            "http://169.254.169.254/latest",
        ):
            _, p = run_cc(root, ["fetch", tid, bad_url, "--allow-loopback"], expect_ok=False)
            assert "blocked_address" in p.stderr, f"{bad_url} missing blocked_address: {p.stderr!r}"

        # Relative 2-hop redirect succeeds on loopback
        src, _ = run_cc(root, ["fetch", tid, f"http://127.0.0.1:{PORT}/hop1", "--allow-loopback"])
        assert src["final_url"].endswith("/hop2")

        # >5 redirects refused WITHOUT blocked_address
        _, p_loop = run_cc(root, ["fetch", tid, f"http://127.0.0.1:{PORT}/loop/0", "--allow-loopback"], expect_ok=False)
        assert "blocked_address" not in p_loop.stderr

        # 404 refused WITHOUT blocked_address
        _, p_404 = run_cc(root, ["fetch", tid, f"http://127.0.0.1:{PORT}/missing", "--allow-loopback"], expect_ok=False)
        assert "blocked_address" not in p_404.stderr


def test_03_truncated_pem_and_quote_boundaries():
    with tempfile.TemporaryDirectory(prefix="cc-ho-pem-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "PEM", "--goal", "Scrub"])[0]["line_id"]
        tid = run_cc(root, ["task", "create", "--line", lid, "--question", "Q", "--decision-for", "D", "--author", "a"])[0]["task_id"]

        # Cap mid-PEM so END line is truncated away; must STILL redact BEGIN..EOF!
        src, _ = run_cc(root, ["fetch", tid, f"http://127.0.0.1:{PORT}/secrets-pem", "--allow-loopback", "--max-bytes", "220"])
        assert src["truncated"] is True
        assert src["redactions_count"] >= 4, f"expected >=4 redactions (ghp, AKIA, Bearer, truncated PEM), got {src}"
        txt = open(src["file_path"], encoding="utf-8").read()
        for leak in ("ghp_abcdef", "AKIAIOSFODNN7EXAMPLE", "supersecrettoken12345", "MIIEowIBAAKCAQEA"):
            assert leak not in txt, f"secret leaked into saved copy: {leak}"
        assert "[TRUNCATED]" in txt

        # Quote < 12 chars refused
        short_q = wj(
            tmp,
            "short.json",
            {
                "question": "Q",
                "answer": "A",
                "findings": [
                    {
                        "id": "F1",
                        "claim": "Short",
                        "mark": "sourced",
                        "load_bearing": True,
                        "source_id": src["source_id"],
                        "read_date": "2026-12-29",
                        "quote": "Header text",
                    }
                ],
                "confidence": "low",
                "confidence_why": "x",
                "not_found": [],
                "next_task": "none needed",
            },
        )
        run_cc(root, ["report", "submit", tid, short_q], expect_ok=False)

        # Quote containing [TRUNCATED] refused
        trunc_q = wj(
            tmp,
            "trunc.json",
            {
                "question": "Q",
                "answer": "A",
                "findings": [
                    {
                        "id": "F1",
                        "claim": "Trunc",
                        "mark": "sourced",
                        "load_bearing": True,
                        "source_id": src["source_id"],
                        "read_date": "2026-12-29",
                        "quote": "[TRUNCATED] marker text",
                    }
                ],
                "confidence": "low",
                "confidence_why": "x",
                "not_found": [],
                "next_task": "none needed",
            },
        )
        run_cc(root, ["report", "submit", tid, trunc_q], expect_ok=False)

        # Cyclic derived_from refused
        cyc = wj(
            tmp,
            "cyc.json",
            {
                "question": "Q",
                "answer": "A",
                "findings": [
                    {"id": "A", "claim": "A", "mark": "derived", "load_bearing": True, "derived_from": ["B"], "derivation": "from B"},
                    {"id": "B", "claim": "B", "mark": "derived", "load_bearing": False, "derived_from": ["A"], "derivation": "from A"},
                ],
                "confidence": "low",
                "confidence_why": "x",
                "not_found": [],
                "next_task": "none needed",
            },
        )
        run_cc(root, ["report", "submit", tid, cyc], expect_ok=False)


def test_04_two_hop_guess_laundering_and_non_holds_citation():
    with tempfile.TemporaryDirectory(prefix="cc-ho-epist-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "Epist", "--goal", "No laundering"])[0]["line_id"]
        tid = run_cc(root, ["task", "create", "--line", lid, "--question", "Q", "--decision-for", "D", "--author", "alice"])[0]["task_id"]

        rep = wj(
            tmp,
            "r.json",
            {
                "question": "Q",
                "answer": "Speculative chain",
                "findings": [
                    {"id": "G1", "claim": "Guess base", "mark": "guess", "load_bearing": True},
                    {"id": "D1", "claim": "Hop 1", "mark": "derived", "load_bearing": False, "derived_from": ["G1"], "derivation": "hop1"},
                    {"id": "D2", "claim": "Hop 2", "mark": "derived", "load_bearing": False, "derived_from": ["D1"], "derivation": "hop2"},
                    {"id": "U1", "claim": "Unchecked guess", "mark": "guess", "load_bearing": False},
                    {"id": "C1", "claim": "Could not check", "mark": "guess", "load_bearing": True},
                ],
                "confidence": "low",
                "confidence_why": "Guesses",
                "not_found": [],
                "next_task": "none needed",
            },
        )
        rid = run_cc(root, ["report", "submit", tid, rep])[0]["report_id"]
        rev = wj(
            tmp,
            "rev.json",
            {
                "checks": [
                    {"finding_id": "G1", "verdict": "holds", "note": "ok"},
                    {"finding_id": "D2", "verdict": "holds", "note": "ok"},
                    {"finding_id": "C1", "verdict": "could_not_check", "note": "unverifiable"},
                ],
                "counter_search_note": "searched",
                "overall_note": "",
            },
        )
        rev_out, _ = run_cc(root, ["review", "submit", tid, "--reviewer", "bob", rev])
        assert rev_out["report_status"] == "approved"
        assert rev_out["needs_escalation"] is True

        # 2-hop laundering D2 as derived -> REFUSED
        run_cc(
            root,
            [
                "synth",
                "submit",
                lid,
                "--author",
                "eve",
                wj(tmp, "s_bad1.json", {"agreements": [{"id": "S1", "claim": "Hop2", "mark": "derived", "refs": [{"report_id": rid, "finding_id": "D2"}]}], "contradictions": [], "unknowns": [], "next_task": "none needed"}),
            ],
            expect_ok=False,
        )
        # Citing unchecked U1 -> REFUSED
        run_cc(
            root,
            [
                "synth",
                "submit",
                lid,
                "--author",
                "eve",
                wj(tmp, "s_bad2.json", {"agreements": [{"id": "S1", "claim": "U1", "mark": "guess", "refs": [{"report_id": rid, "finding_id": "U1"}]}], "contradictions": [], "unknowns": [], "next_task": "none needed"}),
            ],
            expect_ok=False,
        )
        # Citing could_not_check C1 -> REFUSED
        run_cc(
            root,
            [
                "synth",
                "submit",
                lid,
                "--author",
                "eve",
                wj(tmp, "s_bad3.json", {"agreements": [{"id": "S1", "claim": "C1", "mark": "guess", "refs": [{"report_id": rid, "finding_id": "C1"}]}], "contradictions": [], "unknowns": [], "next_task": "none needed"}),
            ],
            expect_ok=False,
        )
        # Citing D2 honestly as guess -> ACCEPTED
        run_cc(
            root,
            [
                "synth",
                "submit",
                lid,
                "--author",
                "eve",
                wj(tmp, "s_ok.json", {"agreements": [{"id": "S1", "claim": "Hop2", "mark": "guess", "refs": [{"report_id": rid, "finding_id": "D2"}]}], "contradictions": [], "unknowns": [], "next_task": "none needed"}),
            ],
        )


def test_05_union_find_transitive_dedupe():
    with tempfile.TemporaryDirectory(prefix="cc-ho-uf-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "UF", "--goal", "Transitive dedupe"])[0]["line_id"]

        def make_approved(name, path, quote, ver=None):
            if ver is not None:
                HeldOutHandler.version_a = ver
            tid = run_cc(root, ["task", "create", "--line", lid, "--question", name, "--decision-for", "D", "--author", "alice"])[0]["task_id"]
            sid = run_cc(root, ["fetch", tid, f"http://127.0.0.1:{PORT}{path}", "--allow-loopback"])[0]["source_id"]
            rid = run_cc(
                root,
                [
                    "report",
                    "submit",
                    tid,
                    wj(
                        tmp,
                        f"rep-{name}.json",
                        {
                            "question": name,
                            "answer": "ok",
                            "findings": [{"id": "F1", "claim": name, "mark": "sourced", "load_bearing": True, "source_id": sid, "read_date": "2026-12-29", "quote": quote}],
                            "confidence": "medium",
                            "confidence_why": "ok",
                            "not_found": [],
                            "next_task": "none needed",
                        },
                    ),
                ],
            )[0]["report_id"]
            run_cc(
                root,
                [
                    "review",
                    "submit",
                    tid,
                    "--reviewer",
                    "bob",
                    wj(tmp, f"rev-{name}.json", {"checks": [{"finding_id": "F1", "verdict": "holds", "note": "ok"}], "counter_search_note": "ok", "overall_note": ""}),
                ],
            )
            return rid

        r1 = make_approved("t1", "/uf-a", "exact shared sentence for alpha origin test.", ver=1)
        r2 = make_approved("t2", "/uf-a", "updated exact sentence for alpha origin test.", ver=2)
        r3 = make_approved("t3", "/uf-b-mirror-v2", "updated exact sentence for alpha origin test.")
        r4 = make_approved("t4", "/uf-c-indep", "Completely independent source gamma: distinct URL")

        syn, _ = run_cc(
            root,
            [
                "synth",
                "submit",
                lid,
                "--author",
                "carol",
                wj(
                    tmp,
                    "syn.json",
                    {
                        "agreements": [
                            {"id": "S_CHAIN", "claim": "Transitive chain", "mark": "sourced", "refs": [{"report_id": r1, "finding_id": "F1"}, {"report_id": r2, "finding_id": "F1"}, {"report_id": r3, "finding_id": "F1"}]},
                            {"id": "S_TWO", "claim": "Chain plus indep", "mark": "sourced", "refs": [{"report_id": r1, "finding_id": "F1"}, {"report_id": r3, "finding_id": "F1"}, {"report_id": r4, "finding_id": "F1"}]},
                        ],
                        "contradictions": [],
                        "unknowns": [],
                        "next_task": "none needed",
                    },
                ),
            ],
        )
        assert syn["independent_sources"]["S_CHAIN"] == 1, f"transitive union-find failed: {syn}"
        assert syn["independent_sources"]["S_TWO"] == 2, f"expected 2 independent origins: {syn}"


def test_06_schedule_cadences_pause_no_accrual_and_naive_now():
    with tempfile.TemporaryDirectory(prefix="cc-ho-sch-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "Sch", "--goal", "Cadences"])[0]["line_id"]

        # Naive timestamp without timezone must fail
        run_cc(root, ["tick", "--now", "2026-12-01T09:00:00"], expect_ok=False)

        # Monthly schedule on day 15 at 06:30
        sm = run_cc(
            root,
            ["schedule", "create", "--line", lid, "--question", "Monthly Q", "--decision-for", "D", "--cadence", "monthly", "--day", "15", "--at", "06:30", "--now", "2026-12-01T00:00:00Z"],
        )[0]
        sid = sm["schedule_id"]
        assert sm["next_due_at"] == "2026-12-15T06:30:00Z"

        # Pause on pending_approval refused
        run_cc(root, ["schedule", "pause", sid, "--now", "2026-12-01T00:05:00Z"], expect_ok=False)
        run_cc(root, ["schedule", "approve", sid, "--now", "2026-12-01T00:10:00Z"])
        # Approve on active refused
        run_cc(root, ["schedule", "approve", sid, "--now", "2026-12-01T00:11:00Z"], expect_ok=False)

        # Pause across Dec 15 & Jan 15 -> resume Jan 20 -> NO accrued missed runs!
        run_cc(root, ["schedule", "pause", sid, "--now", "2026-12-10T00:00:00Z"])
        res, _ = run_cc(root, ["schedule", "resume", sid, "--now", "2027-01-20T00:00:00Z"])
        assert res["next_due_at"] == "2027-02-15T06:30:00Z", f"unexpected next_due_at after resume: {res}"
        t_none, _ = run_cc(root, ["tick", "--now", "2027-01-21T00:00:00Z"])
        assert t_none["created_tasks"] == []


def test_07_quiet_scheduled_report_vs_charter_brakes():
    with tempfile.TemporaryDirectory(prefix="cc-ho-quiet-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "Quiet", "--goal", "Watch"])[0]["line_id"]
        ch = wj(
            tmp,
            "ch.json",
            {
                "goal": "Watch",
                "in_scope": ["status"],
                "out_of_scope": [],
                "follow_up_rules": [{"id": "R1", "when": "always", "action": "follow_up"}],
                "finished_when": "done",
                "must_escalate": [],
                "max_rounds": 1,
                "max_open_questions": 2,
                "max_output_tokens": 200,
            },
        )
        run_cc(root, ["charter", "set", lid, ch])
        run_cc(root, ["charter", "approve", lid])

        tid = run_cc(root, ["task", "create", "--line", lid, "--question", "Quiet check", "--decision-for", "Watch", "--author", "a"])[0]["task_id"]
        rid = run_cc(
            root,
            [
                "report",
                "submit",
                tid,
                wj(tmp, "r.json", {"question": "Quiet check", "answer": "Nothing changed.", "findings": [{"id": "F1", "claim": "Same", "mark": "guess", "load_bearing": True}], "confidence": "high", "confidence_why": "Same", "not_found": [], "next_task": "none needed"}),
                "--no-changed",
            ],
        )[0]["report_id"]
        run_cc(
            root,
            ["review", "submit", tid, "--reviewer", "b", wj(tmp, "rev.json", {"checks": [{"finding_id": "F1", "verdict": "holds", "note": "ok"}], "counter_search_note": "ok", "overall_note": ""})],
        )

        # Decide on quiet report with found_new=False must NOT increment rounds or empty_rounds_streak!
        dec, _ = run_cc(
            root,
            [
                "decide",
                lid,
                wj(tmp, "d.json", {"action": "follow_up", "rule_id": "R1", "source_report_id": rid, "rationale": "Routine", "found_new": False, "question": "Next check", "decision_for": "Watch"}),
            ],
        )
        assert dec["created_task_id"] is not None
        cs, _ = run_cc(root, ["charter", "show", lid])
        assert cs["rounds_since_checkin"] == 0, f"quiet report incremented rounds: {cs}"
        assert cs["empty_rounds_streak"] == 0, f"quiet report incremented empty streak: {cs}"

        # Recording tokens over 200 on quiet report DOES trip limit_tokens!
        tok, _ = run_cc(root, ["tokens", "record", "--line", lid, "--role", "writer", "--task", tid, "--tokens-out", "250"])
        assert tok["limit_tripped"] is True and tok["line_status"] == "paused"


def test_08_two_empty_rounds_streak_and_reset():
    with tempfile.TemporaryDirectory(prefix="cc-ho-empty-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "Empty", "--goal", "Stop on stall"])[0]["line_id"]
        ch = wj(
            tmp,
            "ch.json",
            {
                "goal": "Stop on stall",
                "in_scope": ["x"],
                "out_of_scope": [],
                "follow_up_rules": [{"id": "R1", "when": "x", "action": "follow_up"}],
                "finished_when": "x",
                "must_escalate": [],
                "max_rounds": 10,
                "max_open_questions": 3,
                "max_output_tokens": 99999,
            },
        )
        run_cc(root, ["charter", "set", lid, ch])
        run_cc(root, ["charter", "approve", lid])

        def complete_task(tid, idx):
            rid = run_cc(
                root,
                ["report", "submit", tid, wj(tmp, f"r{idx}.json", {"question": f"Q{idx}", "answer": "A", "findings": [{"id": "F1", "claim": "c", "mark": "guess", "load_bearing": True}], "confidence": "low", "confidence_why": "x", "not_found": [], "next_task": "next"}), "--author", "a"],
            )[0]["report_id"]
            run_cc(root, ["review", "submit", tid, "--reviewer", "b", wj(tmp, f"v{idx}.json", {"checks": [{"finding_id": "F1", "verdict": "holds", "note": "ok"}], "counter_search_note": "ok", "overall_note": ""})])
            return rid

        t1 = run_cc(root, ["task", "create", "--line", lid, "--question", "Q1", "--decision-for", "D", "--author", "a"])[0]["task_id"]
        r1 = complete_task(t1, 1)
        d1, _ = run_cc(root, ["decide", lid, wj(tmp, "d1.json", {"action": "follow_up", "rule_id": "R1", "source_report_id": r1, "rationale": "r", "found_new": False, "question": "Q2", "decision_for": "D"})])
        r2 = complete_task(d1["created_task_id"], 2)
        d2, _ = run_cc(root, ["decide", lid, wj(tmp, "d2.json", {"action": "follow_up", "rule_id": "R1", "source_report_id": r2, "rationale": "r", "found_new": True, "question": "Q3", "decision_for": "D"})])
        assert run_cc(root, ["charter", "show", lid])[0]["empty_rounds_streak"] == 0
        r3 = complete_task(d2["created_task_id"], 3)
        d3, _ = run_cc(root, ["decide", lid, wj(tmp, "d3.json", {"action": "follow_up", "rule_id": "R1", "source_report_id": r3, "rationale": "r", "found_new": False, "question": "Q4", "decision_for": "D"})])
        r4 = complete_task(d3["created_task_id"], 4)
        d4, _ = run_cc(root, ["decide", lid, wj(tmp, "d4.json", {"action": "follow_up", "rule_id": "R1", "source_report_id": r4, "rationale": "r", "found_new": False, "question": "Q5", "decision_for": "D"})])
        assert d4["stop_reason"] == "two_empty_rounds"
        assert d4["line_status"] == "stopped"
        assert d4["created_task_id"] is None


def test_09_multi_harness_per_role_and_retry_recovery():
    with tempfile.TemporaryDirectory(prefix="cc-ho-multi-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "Multi", "--goal", "Mix harnesses"])[0]["line_id"]
        ch = wj(
            tmp,
            "ch.json",
            {
                "goal": "Mix harnesses",
                "in_scope": ["x"],
                "out_of_scope": [],
                "follow_up_rules": [{"id": "R1", "when": "x", "action": "emit_report"}],
                "finished_when": "x",
                "must_escalate": [],
                "max_rounds": 3,
                "max_open_questions": 2,
                "max_output_tokens": 5000,
            },
        )
        run_cc(root, ["charter", "set", lid, ch])
        run_cc(root, ["charter", "approve", lid])

        writer_py = os.path.join(tmp, "writer.py")
        with open(writer_py, "w", encoding="utf-8") as f:
            f.write(
                f"""import json, sys
req = json.load(sys.stdin)
m = {{"tokens_in": 40, "tokens_out": 20, "tokens_cached": 0, "cost_usd": 0.002, "adapter": "claude-writer", "model": "opus"}}
if not req["sources"]:
    print(json.dumps({{"ok": True, "fetch_urls": ["http://127.0.0.1:{PORT}/hop2"], "metrics": m}}))
elif req["retry_error"] is None:
    # Deliberately submit a misquoted string first -> must receive retry_error!
    print(json.dumps({{"ok": True, "payload": {{"question": req["task"]["question"], "answer": "bad", "findings": [{{"id": "F1", "claim": "c", "mark": "sourced", "load_bearing": True, "source_id": req["sources"][0]["source_id"], "read_date": "2026-12-29", "quote": "Redirect destination reached: WRONG NUMBER 0000"}}], "confidence": "high", "confidence_why": "x", "not_found": [], "next_task": "none needed"}}, "metrics": m}}))
else:
    print(json.dumps({{"ok": True, "payload": {{"question": req["task"]["question"], "answer": "fixed", "findings": [{{"id": "F1", "claim": "c", "mark": "sourced", "load_bearing": True, "source_id": req["sources"][0]["source_id"], "read_date": "2026-12-29", "quote": "Redirect destination reached: verified alpha payload 9942."}}], "confidence": "high", "confidence_why": "fixed", "not_found": [], "next_task": "none needed"}}, "metrics": m}}))
"""
            )
        reviewer_py = os.path.join(tmp, "reviewer.py")
        with open(reviewer_py, "w", encoding="utf-8") as f:
            f.write(
                """import json, sys
req = json.load(sys.stdin)
m = {"tokens_in": 30, "tokens_out": 15, "tokens_cached": 0, "cost_usd": 0.001, "adapter": "gemini-reviewer", "model": "neon"}
print(json.dumps({"ok": True, "payload": {"checks": [{"finding_id": "F1", "verdict": "holds", "note": "ok"}], "counter_search_note": "ok", "overall_note": "ok"}, "metrics": m}))
"""
            )
        planner_py = os.path.join(tmp, "planner.py")
        with open(planner_py, "w", encoding="utf-8") as f:
            f.write(
                """import json, sys
req = json.load(sys.stdin)
m = {"tokens_in": 20, "tokens_out": 10, "tokens_cached": 0, "cost_usd": 0.001, "adapter": "codex-planner", "model": "gpt"}
if req["report"] is None:
    p = {"action": "follow_up", "rule_id": "goal", "source_report_id": None, "rationale": "start", "found_new": True, "question": "Check payload", "decision_for": "D"}
else:
    p = {"action": "emit_report", "rule_id": "R1", "source_report_id": req["report"]["report_id"], "rationale": "done", "found_new": True}
print(json.dumps({"ok": True, "payload": p, "metrics": m}))
"""
            )
        out, _ = run_cc(
            root,
            [
                "run",
                lid,
                "--writer-cmd",
                f"{sys.executable} {writer_py}",
                "--reviewer-cmd",
                f"{sys.executable} {reviewer_py}",
                "--planner-cmd",
                f"{sys.executable} {planner_py}",
                "--allow-loopback",
            ],
        )
        assert out["stop_reason"] == "finished"
        met, _ = run_cc(root, ["metrics", "--line", lid])
        assert set(met["by_role"].keys()) >= {"writer", "reviewer", "planner"}
        assert met["totals"]["cost_usd"] is not None and met["totals"]["cost_usd"] > 0


def test_10_worker_failure_and_broken_notify_non_blocking():
    with tempfile.TemporaryDirectory(prefix="cc-ho-fail-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "Fail", "--goal", "Resilience"])[0]["line_id"]
        ch = wj(
            tmp,
            "ch.json",
            {
                "goal": "Resilience",
                "in_scope": ["x"],
                "out_of_scope": [],
                "follow_up_rules": [{"id": "R1", "when": "x", "action": "follow_up"}],
                "finished_when": "x",
                "must_escalate": [],
                "max_rounds": 3,
                "max_open_questions": 2,
                "max_output_tokens": 5000,
            },
        )
        run_cc(root, ["charter", "set", lid, ch])
        run_cc(root, ["charter", "approve", lid])

        bad_w = os.path.join(tmp, "bad_w.py")
        open(bad_w, "w").write("import sys; sys.exit(7)\n")
        bad_n = os.path.join(tmp, "bad_n.py")
        open(bad_n, "w").write("import sys; sys.exit(1)\n")

        out, _ = run_cc(root, ["run", lid, "--worker-cmd", f"{sys.executable} {bad_w}", "--notify-cmd", f"{sys.executable} {bad_n}"])
        assert out["stop_reason"] == "worker_failed"
        assert out["line_status"] == "paused"
        assert out["checkin_id"] is not None


def test_11_fork_drop_and_open_questions_rollback():
    with tempfile.TemporaryDirectory(prefix="cc-ho-fork-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        lid = run_cc(root, ["line", "create", "--title", "Parent", "--goal", "G"])[0]["line_id"]
        ch = wj(
            tmp,
            "ch.json",
            {
                "goal": "G",
                "in_scope": ["x"],
                "out_of_scope": [],
                "follow_up_rules": [
                    {"id": "R-FU", "when": "x", "action": "follow_up"},
                    {"id": "R-FK", "when": "x", "action": "fork_line"},
                ],
                "finished_when": "x",
                "must_escalate": [],
                "max_rounds": 5,
                "max_open_questions": 1,
                "max_output_tokens": 5000,
            },
        )
        run_cc(root, ["charter", "set", lid, ch])
        run_cc(root, ["charter", "approve", lid])

        t1 = run_cc(root, ["task", "create", "--line", lid, "--question", "Q1", "--decision-for", "D", "--author", "a"])[0]["task_id"]
        # Second open task via task create must fail with limit_open_questions
        _, p_cap = run_cc(root, ["task", "create", "--line", lid, "--question", "Q2", "--decision-for", "D", "--author", "a"], expect_ok=False)
        assert "limit_open_questions" in p_cap.stderr

        # Approve t1, create fork, then DROP the fork check-in -> child status == stopped
        r1 = run_cc(
            root,
            ["report", "submit", t1, wj(tmp, "r1.json", {"question": "Q1", "answer": "A", "findings": [{"id": "F1", "claim": "c", "mark": "guess", "load_bearing": True}], "confidence": "low", "confidence_why": "x", "not_found": [], "next_task": "next"})],
        )[0]["report_id"]
        run_cc(root, ["review", "submit", t1, "--reviewer", "b", wj(tmp, "v1.json", {"checks": [{"finding_id": "F1", "verdict": "holds", "note": "ok"}], "counter_search_note": "ok", "overall_note": ""})])
        fk, _ = run_cc(
            root,
            ["decide", lid, wj(tmp, "fk.json", {"action": "fork_line", "rule_id": "R-FK", "source_report_id": r1, "rationale": "lead", "found_new": True, "fork_title": "Child", "fork_goal": "CG"})],
        )
        ci_drop, _ = run_cc(root, ["checkin", "approve", fk["checkin_id"], "--action", "drop"])
        assert ci_drop["line_status"] == "stopped"

        # Open a task so open_tasks == 1, then verify decide follow_up fails with limit_open_questions AND rolls back rounds_since_checkin!
        before_rounds = run_cc(root, ["charter", "show", lid])[0]["rounds_since_checkin"]
        t2 = run_cc(root, ["task", "create", "--line", lid, "--question", "Q2", "--decision-for", "D", "--author", "a"])[0]["task_id"]
        r2 = run_cc(
            root,
            ["report", "submit", t2, wj(tmp, "r2.json", {"question": "Q2", "answer": "A", "findings": [{"id": "F1", "claim": "c", "mark": "guess", "load_bearing": True}], "confidence": "low", "confidence_why": "x", "not_found": [], "next_task": "next"})],
        )[0]["report_id"]
        run_cc(root, ["review", "submit", t2, "--reviewer", "b", wj(tmp, "v2.json", {"checks": [{"finding_id": "F1", "verdict": "holds", "note": "ok"}], "counter_search_note": "ok", "overall_note": ""})])
        # Create an open task so open_tasks == 1 == max_open_questions
        run_cc(root, ["task", "create", "--line", lid, "--question", "Q3", "--decision-for", "D", "--author", "a"])
        _, p_dec_cap = run_cc(
            root,
            ["decide", lid, wj(tmp, "d_cap.json", {"action": "follow_up", "rule_id": "R-FU", "source_report_id": r2, "rationale": "r", "found_new": True, "question": "Q4", "decision_for": "D"})],
            expect_ok=False,
        )
        assert "limit_open_questions" in p_dec_cap.stderr
        after_rounds = run_cc(root, ["charter", "show", lid])[0]["rounds_since_checkin"]
        assert after_rounds == before_rounds, f"rounds_since_checkin was not rolled back: {before_rounds} -> {after_rounds}"


def test_12_human_docs_and_examples_audit():
    readme = open(os.path.join(REPO, "README.md"), encoding="utf-8").read()
    threat = open(os.path.join(REPO, "docs", "threat-model.md"), encoding="utf-8").read().lower()
    cli_doc = open(os.path.join(REPO, "docs", "cli.md"), encoding="utf-8").read()

    assert len(readme) >= 1200, "README.md too sparse for a newcomer guide"
    assert "docs/threat-model.md" in readme and "docs/cli.md" in readme, "README.md should link to docs/"
    assert "examples/" in readme, "README.md should link to examples/"

    # Threat model honesty checks (R2.6 & R3.6)
    assert any(k in threat for k in ("prompt injection", "data is not instruction", "untrusted", "ignore your charter")), (
        "docs/threat-model.md missing discussion of untrusted page / prompt injection"
    )
    for kw in ("hidden", "proof"):
        assert kw in threat, f"docs/threat-model.md missing discussion of {kw!r}"

    # Verify CLI docs cover all core commands
    for cmd in ("init", "line", "task", "fetch", "report", "review", "checkin", "synth", "schedule", "tick", "charter", "decide", "tokens", "metrics", "status", "run"):
        assert cmd in cli_doc, f"docs/cli.md missing command {cmd!r}"

    # Python examples compile cleanly & shell examples pass sh -n
    for py_ex in ("examples/mock_worker.py", "examples/mock_notify.py"):
        p = os.path.join(REPO, py_ex)
        assert os.path.isfile(p), f"missing {py_ex}"
        py_compile.compile(p, doraise=True)
    for sh_ex in ("examples/claude-worker.sh", "examples/notify-slack.sh", "examples/notify-twilio.sh"):
        p = os.path.join(REPO, sh_ex)
        assert os.path.isfile(p), f"missing {sh_ex}"
        subprocess.run(["sh", "-n", p], check=True)


try:
    check("01_packaging_zero_deps", test_01_packaging_zero_deps)
    check("02_ssrf_and_redirect_gauntlet", test_02_ssrf_and_redirect_gauntlet)
    check("03_truncated_pem_and_quote_boundaries", test_03_truncated_pem_and_quote_boundaries)
    check("04_two_hop_guess_laundering_and_non_holds_citation", test_04_two_hop_guess_laundering_and_non_holds_citation)
    check("05_union_find_transitive_dedupe", test_05_union_find_transitive_dedupe)
    check("06_schedule_cadences_pause_no_accrual_and_naive_now", test_06_schedule_cadences_pause_no_accrual_and_naive_now)
    check("07_quiet_scheduled_report_vs_charter_brakes", test_07_quiet_scheduled_report_vs_charter_brakes)
    check("08_two_empty_rounds_streak_and_reset", test_08_two_empty_rounds_streak_and_reset)
    check("09_multi_harness_per_role_and_retry_recovery", test_09_multi_harness_per_role_and_retry_recovery)
    check("10_worker_failure_and_broken_notify_non_blocking", test_10_worker_failure_and_broken_notify_non_blocking)
    check("11_fork_drop_and_open_questions_rollback", test_11_fork_drop_and_open_questions_rollback)
    check("12_human_docs_and_examples_audit", test_12_human_docs_and_examples_audit)
finally:
    srv.shutdown()

print(f"\nHELD-OUT SCORE: {passed}/{passed + len(failed)} passed")
if failed:
    sys.exit(1)
PY