#!/usr/bin/env bash
# Shared in-loop acceptance check for PRD-A CrossCheck — Epic 4 (frozen).
# Run from the root of the crosscheck working checkout.
set -euo pipefail

REPO_ROOT="$(pwd)"

if [ "${SKIP_UNITTEST:-0}" != "1" ]; then
    echo "==> [acceptance:E4] Running stdlib unittest suite"
    PYTHONPATH="$REPO_ROOT" python3 -m unittest discover -s tests
fi

echo "==> [acceptance:E4] Checking example shell templates with sh -n"
for f in examples/claude-worker.sh examples/notify-slack.sh examples/notify-twilio.sh; do
    test -f "$REPO_ROOT/$f" || { echo "FAIL: missing $f" >&2; exit 1; }
    sh -n "$REPO_ROOT/$f"
done
for f in examples/mock_worker.py examples/mock_notify.py README.md docs/threat-model.md docs/cli.md; do
    test -f "$REPO_ROOT/$f" || { echo "FAIL: missing $f" >&2; exit 1; }
done

echo "==> [acceptance:E4] Running black-box E4 contract checks"
PYTHONPATH="$REPO_ROOT" python3 - "$REPO_ROOT" <<'PY'
import http.server
import json
import os
import stat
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
        return json.loads(p.stdout)
    assert p.returncode != 0, f"cmd {args} unexpectedly succeeded\nstdout={p.stdout}"
    assert p.stdout.strip() == ""
    return None


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def do_GET(self):
        body = b"Verified telemetry: battery pack capacity increased by 22 percent in 2026 trials.\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(body)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

try:
    with tempfile.TemporaryDirectory(prefix="cc-acc-e4-") as tmp:
        root = os.path.join(tmp, "cc")
        run_cc(root, ["init"])
        line_id = run_cc(root, ["line", "create", "--title", "Battery", "--goal", "Assess 2026 battery gains"])["line_id"]

        # Schedule on line so we verify charter pause cascades to schedules
        sid = run_cc(
            root,
            [
                "schedule",
                "create",
                "--line",
                line_id,
                "--question",
                "Weekly check",
                "--decision-for",
                "Watch",
                "--cadence",
                "weekly",
                "--at",
                "10:00",
                "--now",
                "2026-12-01T08:00:00Z",
            ],
        )["schedule_id"]
        run_cc(root, ["schedule", "approve", sid, "--now", "2026-12-01T08:05:00Z"])

        # 1. Charter set, approve, tighten (stays active), widen (resets approval)
        charter_path = os.path.join(tmp, "charter.json")
        charter_obj = {
            "goal": "Assess 2026 battery gains",
            "in_scope": ["capacity", "cost"],
            "out_of_scope": ["stock price"],
            "follow_up_rules": [
                {"id": "R-DEEPEN", "when": "Need follow-up", "action": "follow_up"},
                {"id": "R-FORK", "when": "Adjacent topic", "action": "fork_line"},
            ],
            "finished_when": "Capacity verified",
            "must_escalate": ["safety recall"],
            "max_rounds": 2,
            "max_open_questions": 2,
            "max_output_tokens": 5000,
        }
        with open(charter_path, "w", encoding="utf-8") as f:
            json.dump(charter_obj, f)

        c1 = run_cc(root, ["charter", "set", line_id, charter_path])
        assert c1["status"] == "pending_approval"
        run_cc(root, ["charter", "approve", line_id])

        # Lowering max_rounds stays active
        charter_obj["max_rounds"] = 1
        with open(charter_path, "w", encoding="utf-8") as f:
            json.dump(charter_obj, f)
        c_tight = run_cc(root, ["charter", "set", line_id, charter_path])
        assert c_tight["status"] == "active" and c_tight["approval_reset"] is False

        # Increasing max_rounds resets approval
        charter_obj["max_rounds"] = 3
        with open(charter_path, "w", encoding="utf-8") as f:
            json.dump(charter_obj, f)
        c_wide = run_cc(root, ["charter", "set", line_id, charter_path])
        assert c_wide["status"] == "pending_approval" and c_wide["approval_reset"] is True

        # Reset back to max_rounds = 1 and approve for the run test
        charter_obj["max_rounds"] = 1
        with open(charter_path, "w", encoding="utf-8") as f:
            json.dump(charter_obj, f)
        run_cc(root, ["charter", "set", line_id, charter_path])
        run_cc(root, ["charter", "approve", line_id])

        # 2. Mock notify receiver + mock multi-step worker script
        notify_log = os.path.join(tmp, "notify.jsonl")
        notify_script = os.path.join(tmp, "mock_notify.py")
        with open(notify_script, "w", encoding="utf-8") as f:
            f.write(
                f"import sys, json\n"
                f"data = json.load(sys.stdin)\n"
                f"open({notify_log!r}, 'a', encoding='utf-8').write(json.dumps(data) + '\\n')\n"
            )

        state_file = os.path.join(tmp, "worker_state.json")
        worker_script = os.path.join(tmp, "mock_worker.py")
        with open(worker_script, "w", encoding="utf-8") as f:
            f.write(
                f"""import json, os, sys
req = json.load(sys.stdin)
step = req["step"]
st = json.load(open({state_file!r})) if os.path.exists({state_file!r}) else {{"decides": 0}}
metrics = {{"tokens_in": 100, "tokens_out": 50, "tokens_cached": 20, "cost_usd": 0.001, "adapter": "mock", "model": "stub-1"}}

if step == "write":
    if not req["sources"]:
        out = {{"ok": True, "fetch_urls": ["http://127.0.0.1:{port}/telemetry"], "metrics": metrics}}
    else:
        src = req["sources"][0]
        assert "battery pack capacity" in src["text"]
        out = {{
            "ok": True,
            "changed": True,
            "payload": {{
                "question": req["task"]["question"],
                "answer": "Battery capacity rose 22%.",
                "findings": [{{
                    "id": "F1",
                    "claim": "Capacity rose 22%",
                    "mark": "sourced",
                    "load_bearing": True,
                    "source_id": src["source_id"],
                    "read_date": "2026-12-29",
                    "quote": "battery pack capacity increased by 22 percent in 2026 trials."
                }}],
                "confidence": "high",
                "confidence_why": "Verified telemetry",
                "not_found": [],
                "next_task": "Check thermal limits"
            }},
            "metrics": metrics,
        }}
elif step == "review":
    assert req["report"]["report_id"]
    out = {{
        "ok": True,
        "payload": {{
            "checks": [{{"finding_id": "F1", "verdict": "holds", "note": "Verified verbatim"}}],
            "counter_search_note": "Checked counter evidence",
            "overall_note": "Approved",
        }},
        "metrics": metrics,
    }}
elif step == "decide":
    if req["report"] is None:
        out = {{
            "ok": True,
            "payload": {{
                "action": "follow_up",
                "rule_id": "goal",
                "source_report_id": None,
                "rationale": "Initial question from goal",
                "found_new": True,
                "question": "Did battery capacity rise in 2026?",
                "decision_for": "Hardware roadmap",
            }},
            "metrics": metrics,
        }}
    else:
        st["decides"] += 1
        json.dump(st, open({state_file!r}, "w"))
        rid = req["report"]["report_id"]
        if st["decides"] == 1:
            # First decide attempts follow_up -> trips max_rounds=1 cleanly!
            out = {{
                "ok": True,
                "payload": {{
                    "action": "follow_up",
                    "rule_id": "R-DEEPEN",
                    "source_report_id": rid,
                    "rationale": "Need thermal check",
                    "found_new": True,
                    "question": "What are thermal limits?",
                    "decision_for": "Safety",
                }},
                "metrics": metrics,
            }}
        elif st["decides"] == 2:
            # After continue, resumes on same report (not double-counted!) -> fork_line!
            out = {{
                "ok": True,
                "payload": {{
                    "action": "fork_line",
                    "rule_id": "R-FORK",
                    "source_report_id": rid,
                    "rationale": "Adjacent supply chain topic",
                    "found_new": True,
                    "fork_title": "Lithium Supply",
                    "fork_goal": "Check lithium supply constraints",
                    "parent_finding_id": "F1",
                }},
                "metrics": metrics,
            }}
        else:
            # Final resume -> emit_report!
            out = {{
                "ok": True,
                "payload": {{
                    "action": "emit_report",
                    "rule_id": "R-DEEPEN",
                    "source_report_id": rid,
                    "rationale": "Goal met",
                    "found_new": True,
                    "title": "Battery Brief",
                }},
                "metrics": metrics,
            }}
print(json.dumps(out))
"""
            )

        wcmd = f"{sys.executable} {worker_script}"
        ncmd = f"{sys.executable} {notify_script}"

        # 3. Run #1: goal -> write(fetch) -> write(report) -> review -> decide -> hits max_rounds=1!
        r1 = run_cc(
            root,
            ["run", line_id, "--worker-cmd", wcmd, "--notify-cmd", ncmd, "--allow-loopback", "--now", "2026-12-01T09:00:00Z"],
        )
        assert r1["stop_reason"] == "limit_rounds", f"unexpected run1: {r1}"
        assert r1["line_status"] == "paused"
        assert r1["checkin_id"] is not None
        # Schedule must have been paused by line limit
        s_paused = next(s for s in run_cc(root, ["schedule", "list", "--line", line_id])["schedules"] if s["schedule_id"] == sid)
        assert s_paused["status"] == "paused" and s_paused["pause_reason"] == "line_paused_or_limit"

        # 4. Continue check-in -> resets rounds & resumes schedule!
        run_cc(root, ["checkin", "approve", r1["checkin_id"], "--action", "continue", "--now", "2026-12-01T09:30:00Z"])
        s_resumed = next(s for s in run_cc(root, ["schedule", "list", "--line", line_id])["schedules"] if s["schedule_id"] == sid)
        assert s_resumed["status"] == "active"

        # 5. Run #2: resumes cleanly without double-counting R1 -> forks child line!
        r2 = run_cc(
            root,
            ["run", line_id, "--worker-cmd", wcmd, "--notify-cmd", ncmd, "--allow-loopback", "--now", "2026-12-01T10:00:00Z"],
        )
        assert r2["stop_reason"] == "forked", f"unexpected run2: {r2}"
        assert r2["line_status"] == "open"
        assert len(r2["forked_lines"]) == 1
        child_id = r2["forked_lines"][0]
        child_line = next(l for l in run_cc(root, ["line", "list"])["lines"] if l["line_id"] == child_id)
        assert child_line["status"] == "pending_approval"
        assert child_line["parent_line_id"] == line_id
        # Approve child fork check-in -> opens child line
        fork_ci = next(
            c for c in run_cc(root, ["checkin", "list", "--line", child_id, "--status", "open"])["checkins"]
            if c["kind"] == "fork_approval"
        )
        ci_fork_res = run_cc(root, ["checkin", "approve", fork_ci["checkin_id"], "--action", "approve"])
        assert ci_fork_res["line_status"] == "open"

        # 6. Run #3: emit_report finishes parent line!
        r3 = run_cc(
            root,
            ["run", line_id, "--worker-cmd", wcmd, "--notify-cmd", ncmd, "--allow-loopback", "--now", "2026-12-01T11:00:00Z"],
        )
        assert r3["stop_reason"] == "finished", f"unexpected run3: {r3}"
        assert r3["line_status"] == "closed"
        assert r3["report_path"] and os.path.isfile(r3["report_path"])
        brief_json = r3["report_path"][:-3] + ".json"
        assert os.path.isfile(brief_json), f"missing brief json: {brief_json}"
        bj = json.load(open(brief_json, encoding="utf-8"))
        for k in ("line_id", "title", "findings", "sources", "unknowns", "forked_lines", "metrics"):
            assert k in bj, f"brief json missing key {k}"

        # 7. Notifications captured
        events = [json.loads(line)["event"] for line in open(notify_log, encoding="utf-8") if line.strip()]
        assert "checkin_needed" in events
        assert "line_forked" in events
        assert "report_ready" in events
        assert "line_finished" in events

        # 8. Metrics recorded cleanly
        m = run_cc(root, ["metrics", "--line", line_id])
        assert m["totals"]["tokens_out"] > 0
        assert m["totals"]["duration_ms"] >= 0
        assert m["totals"]["reports_approved"] >= 1
        assert m["totals"]["forks"] >= 1
        assert "writer" in m["by_role"] and "reviewer" in m["by_role"] and "planner" in m["by_role"]
        assert len(m["by_task"]) >= 1

        # 9. Fail-closed null tokens_out on child line with active charter
        run_cc(root, ["charter", "set", child_id, charter_path])
        run_cc(root, ["charter", "approve", child_id])
        tok_fail = run_cc(root, ["tokens", "record", "--line", child_id, "--role", "writer", "--tokens-out", "null"])
        assert tok_fail["limit_tripped"] is True
        assert tok_fail["line_status"] == "paused"
        assert tok_fail["checkin_id"] is not None

finally:
    srv.shutdown()

print("ACCEPTANCE E4 PASS")
PY