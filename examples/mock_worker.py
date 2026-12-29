#!/usr/bin/env python3
"""Offline stand-in for an agent: plays writer, reviewer and planner for `crosscheck run`.

It reads one request on stdin and prints one reply on stdout. It asks one question,
quotes the first long line of the page at $MOCK_SOURCE_URL and then finishes. Without
that variable it can only offer a guess. No model is called; the token counts are fake.
"""

import json
import os
import sys
from datetime import date


def write(request):
    url = os.environ.get("MOCK_SOURCE_URL")
    if url and not request["sources"]:
        return {"fetch_urls": [url]}
    finding = {"id": "F1", "load_bearing": True}
    quote = None
    if request["sources"]:
        source = request["sources"][-1]
        lines = [line.strip() for line in source["text"].splitlines()]
        quote = next((line for line in lines if len(line) >= 12 and line.endswith(".")), None)
    if quote:
        finding |= {"claim": f"The source says: {quote}", "mark": "sourced", "quote": quote,
                    "source_id": source["source_id"], "read_date": date.today().isoformat()}
    else:
        finding |= {"claim": "No source was available, so this is a guess.", "mark": "guess"}
    return {"changed": True, "payload": {
        "question": request["task"]["question"],
        "answer": finding["claim"],
        "findings": [finding],
        "confidence": "medium" if quote else "low",
        "confidence_why": "One quoted source" if quote else "No source",
        "not_found": ["A second, independent source"],
        "next_task": "none needed",
    }}


def review(request):
    texts = {source["source_id"]: " ".join(source["text"].split())
             for source in request["sources"]}
    checks = []
    for finding in request["report"]["findings"]:
        quoted = finding["mark"] == "sourced" and (
            " ".join(finding["quote"].split()) in texts.get(finding["source_id"], ""))
        checks.append({"finding_id": finding["id"],
                       "verdict": "holds" if quoted else "could_not_check",
                       "note": "Quote found in the saved copy" if quoted else "Nothing to check"})
    return {"payload": {"checks": checks, "overall_note": "",
                        "counter_search_note": "Mock reviewer: no counter-search was made"}}


def decide(request):
    if request["report"] is None:
        return {"payload": {
            "action": "follow_up", "rule_id": "goal", "source_report_id": None,
            "rationale": "Start from the goal", "found_new": True,
            "question": f"What evidence is there for: {request['line']['goal']}?",
            "decision_for": request["line"]["goal"],
        }}
    return {"payload": {
        "action": "emit_report", "rule_id": "R-DONE", "found_new": True,
        "source_report_id": request["report"]["report_id"],
        "rationale": "The mock planner finishes after one report",
    }}


def main():
    request = json.load(sys.stdin)
    reply = {"write": write, "review": review, "decide": decide}[request["step"]](request)
    metrics = {"tokens_in": 100, "tokens_out": 50, "tokens_cached": 0, "cost_usd": 0.0,
               "adapter": "mock", "model": "none"}
    print(json.dumps({"ok": True, **reply, "metrics": metrics}))


if __name__ == "__main__":
    main()
