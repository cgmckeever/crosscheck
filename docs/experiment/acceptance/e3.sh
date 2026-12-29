#!/usr/bin/env bash
# Shared in-loop acceptance check for PRD-A CrossCheck — Epic 3 (frozen).
# Run from the root of the crosscheck working checkout.
set -euo pipefail

REPO_ROOT="$(pwd)"

if [ "${SKIP_UNITTEST:-0}" != "1" ]; then
    echo "==> [acceptance:E3] Running stdlib unittest suite"
    PYTHONPATH="$REPO_ROOT" python3 -m unittest discover -s tests
fi

echo "==> [acceptance:E3] Running black-box E3 contract checks"
PYTHONPATH="$REPO_ROOT" python3 - "$REPO_ROOT" <<'PY'
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile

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
    assert p.stdout.strip() == ""
    return None


with tempfile.TemporaryDirectory(prefix="cc-acc-e3-") as tmp:
    root = os.path.join(tmp, "cc")
    run_cc(root, ["init"])
    line_id = run_cc(root, ["line", "create", "--title", "Prices", "--goal", "Track daily prices"])["line_id"]

    # 1. Create daily schedule -> pending_approval -> tick does not fire
    sch = run_cc(
        root,
        [
            "schedule",
            "create",
            "--line",
            line_id,
            "--question",
            "Did price change?",
            "--decision-for",
            "Reprice",
            "--cadence",
            "daily",
            "--at",
            "09:00",
            "--pause-after",
            "2",
            "--now",
            "2026-12-01T08:00:00Z",
        ],
    )
    sid = sch["schedule_id"]
    assert sch["status"] == "pending_approval"

    t0 = run_cc(root, ["tick", "--now", "2026-12-01T09:05:00Z"])
    assert t0["created_tasks"] == []

    # 2. Approve, then update resets approval; pause -> update -> resume bypass refused!
    run_cc(root, ["schedule", "approve", sid, "--now", "2026-12-01T08:00:00Z"])
    upd = run_cc(root, ["schedule", "update", sid, "--question", "Did price move?", "--now", "2026-12-01T08:05:00Z"])
    assert upd["status"] == "pending_approval"
    assert upd["approval_reset"] is True
    run_cc(root, ["schedule", "approve", sid, "--now", "2026-12-01T08:10:00Z"])
    run_cc(root, ["schedule", "pause", sid, "--now", "2026-12-01T08:15:00Z"])
    run_cc(root, ["schedule", "update", sid, "--question", "Did price move today?", "--now", "2026-12-01T08:20:00Z"])
    run_cc(root, ["schedule", "resume", sid, "--now", "2026-12-01T08:25:00Z"], expect_ok=False)
    run_cc(root, ["schedule", "approve", sid, "--now", "2026-12-01T08:30:00Z"])

    # 3. Concurrent tick at exact due time -> both exit 0, total created == 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(run_cc, root, ["tick", "--now", "2026-12-01T09:00:00Z"])
        f2 = ex.submit(run_cc, root, ["tick", "--now", "2026-12-01T09:00:00Z"])
        r1, r2 = f1.result(), f2.result()
    created = r1["created_tasks"] + r2["created_tasks"]
    assert len(created) == 1, f"concurrent tick created {len(created)} tasks: {r1}, {r2}"
    assert created[0]["late"] is False
    assert created[0]["slots_covered"] == 1
    task1_id = created[0]["task_id"]

    # 4. Next day while task1 still open -> skipped_open
    t_skip = run_cc(root, ["tick", "--now", "2026-12-02T09:00:00Z"])
    assert t_skip["created_tasks"] == []
    assert any(x["schedule_id"] == sid and x["open_task_id"] == task1_id for x in t_skip["skipped_open"])

    # Helper to submit & approve a scheduled report asking for a decision
    def complete_task(tid, now_iso):
        rep = os.path.join(tmp, f"rep-{tid}.json")
        rev = os.path.join(tmp, f"rev-{tid}.json")
        with open(rep, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "question": "Did price move today?",
                    "answer": "Small bump observed.",
                    "findings": [{"id": "F1", "claim": "Estimated +2%", "mark": "guess", "load_bearing": True}],
                    "confidence": "low",
                    "confidence_why": "Guess",
                    "not_found": [],
                    "next_task": "Approve price adjustment",
                },
                f,
            )
        with open(rev, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "checks": [{"finding_id": "F1", "verdict": "holds", "note": "Guess clearly marked"}],
                    "counter_search_note": "Checked",
                    "overall_note": "",
                },
                f,
            )
        run_cc(root, ["report", "submit", tid, rep, "--author", "alice", "--now", now_iso])
        return run_cc(root, ["review", "submit", tid, "--reviewer", "bob", rev, "--now", now_iso])

    complete_task(task1_id, "2026-12-02T10:00:00Z")

    # 5. Jump 3 days ahead -> coalesces into 1 late run (slots_covered == 3)
    t_late = run_cc(root, ["tick", "--now", "2026-12-05T12:00:00Z"])
    assert len(t_late["created_tasks"]) == 1
    assert t_late["created_tasks"][0]["late"] is True
    assert t_late["created_tasks"][0]["slots_covered"] == 3
    task2_id = t_late["created_tasks"][0]["task_id"]

    # 6. Approving 2nd unanswered decision report triggers auto-pause (pause_after=2)
    complete_task(task2_id, "2026-12-05T13:00:00Z")
    sch_list = run_cc(root, ["schedule", "list", "--line", line_id])["schedules"]
    cur = next(s for s in sch_list if s["schedule_id"] == sid)
    assert cur["status"] == "paused"
    assert cur["pause_reason"] == "unanswered_decisions"
    cis = run_cc(root, ["checkin", "list", "--line", line_id, "--status", "open"])["checkins"]
    pause_ci = next(c for c in cis if c["kind"] == "unanswered_decisions")
    run_cc(root, ["checkin", "approve", pause_ci["checkin_id"], "--action", "continue", "--now", "2026-12-05T14:00:00Z"])
    sch_after = next(s for s in run_cc(root, ["schedule", "list", "--line", line_id])["schedules"] if s["schedule_id"] == sid)
    assert sch_after["status"] == "active"

print("ACCEPTANCE E3 PASS")
PY