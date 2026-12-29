#!/usr/bin/env python3
"""Offline worker stub: plays writer, reviewer and planner with canned logic.

    python3 -m crosscheck run LINE_ID --worker-cmd "python3 examples/mock_worker.py"

Pass a URL to make the writer fetch and quote it:

    --worker-cmd "python3 examples/mock_worker.py http://127.0.0.1:8765/sample-source.txt"

No model is called. It shows the smallest useful implementation of the protocol
described in docs/cli.md.
"""

import json
import re
import sys
from datetime import date

NOT_QUOTABLE = ("[REDACTED]", "[TRUNCATED]")


def quotable_line(text):
    lines = (line.strip() for line in text.splitlines())
    return next((line for line in lines if len(re.sub(r"\s+", " ", line)) >= 12
                 and not any(marker in line for marker in NOT_QUOTABLE)), None)


def write(request, url):
    if url and not request["sources"]:
        return {"fetch_urls": [url]}
    findings = []
    for source in request["sources"]:
        quote = quotable_line(source["text"])
        if quote:
            findings.append({
                "id": f"F{len(findings) + 1}", "claim": f"The source states: {quote}",
                "mark": "sourced", "load_bearing": True, "source_id": source["source_id"],
                "read_date": date.today().isoformat(), "quote": quote})
    if not findings:
        findings = [{"id": "G1", "claim": "Nothing was fetched, so this is only a guess",
                     "mark": "guess", "load_bearing": True}]
    return {"changed": True, "payload": {
        "question": request["task"]["question"], "answer": findings[0]["claim"],
        "findings": findings, "confidence": "low", "confidence_why": "Produced by a stub",
        "not_found": ["A second, independent source"], "next_task": "none needed"}}


def review(request):
    return {"payload": {
        "checks": [{"finding_id": f["id"], "verdict": "holds", "note": "Stub: not really checked"}
                   for f in request["report"]["findings"]],
        "counter_search_note": "Stub: no counter-search was made", "overall_note": ""}}


def decide(request):
    if request["report"] is None:
        return {"payload": {
            "action": "follow_up", "rule_id": "goal", "source_report_id": None,
            "rationale": "Start with the goal itself", "found_new": True,
            "question": request["line"]["goal"], "decision_for": request["line"]["title"]}}
    return {"payload": {
        "action": "emit_report", "rule_id": "", "found_new": True,
        "source_report_id": request["report"]["report_id"],
        "rationale": "The stub always finishes after one report"}}


def main():
    request = json.load(sys.stdin)
    if request["step"] == "write":
        answer = write(request, sys.argv[1] if len(sys.argv) > 1 else None)
    else:
        answer = {"review": review, "decide": decide}[request["step"]](request)
    metrics = {"tokens_in": 0, "tokens_out": 0, "tokens_cached": 0, "cost_usd": None,
               "adapter": "mock", "model": "stub"}
    print(json.dumps({"ok": True, **answer, "metrics": metrics}))


if __name__ == "__main__":
    main()
