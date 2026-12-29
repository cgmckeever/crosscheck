#!/usr/bin/env python3
"""Offline stand-in for an AI worker: reads one request on stdin, writes one answer on stdout.

It plays all three roles with fixed logic, so you can watch a full run without any model:

    python3 -m crosscheck run LINE_ID --worker-cmd "python3 examples/mock_worker.py URL"

URL is optional. With it the writer asks CrossCheck to fetch that page and quotes it;
without it the writer can only offer a guess, and says so.
"""

import json
import sys

METRICS = {
    "tokens_in": 120,
    "tokens_out": 60,
    "tokens_cached": 0,
    "cost_usd": 0.0,
    "adapter": "mock",
    "model": "mock-1",
}


def pick_quote(text):
    """The last line that is long enough and has no redaction or truncation marker."""
    lines = [line.strip() for line in text.splitlines()]
    usable = [line for line in lines if len(line) >= 12 and "[REDACTED]" not in line and "[TRUNCATED]" not in line]
    return usable[-1] if usable else None


def write(request, url):
    if url and not request["sources"]:
        return {"fetch_urls": [url]}
    finding = {"id": "F1", "claim": "No source was available to answer this", "mark": "guess", "load_bearing": True}
    for source in request["sources"]:
        quote = pick_quote(source["text"])
        if quote:
            finding = {
                "id": "F1",
                "claim": quote,
                "mark": "sourced",
                "load_bearing": True,
                "source_id": source["source_id"],
                "read_date": "2026-01-01",
                "quote": quote,
            }
            break
    return {
        "payload": {
            "question": request["task"]["question"],
            "answer": finding["claim"],
            "findings": [finding],
            "confidence": "low",
            "confidence_why": "Canned answer from the mock worker",
            "not_found": ["A second independent source"],
            "next_task": "none needed",
        },
        "changed": True,
    }


def review(request):
    checks = [
        {"finding_id": finding["id"], "verdict": "holds", "note": "Mock check"}
        for finding in request["report"]["findings"]
    ]
    note = "The mock reviewer does not search for counter-evidence"
    return {"payload": {"checks": checks, "counter_search_note": note, "overall_note": ""}}


def decide(request):
    if request["report"] is None:
        return {
            "payload": {
                "action": "follow_up",
                "rule_id": "goal",
                "source_report_id": None,
                "rationale": "First question comes straight from the goal",
                "question": request["line"]["goal"],
                "decision_for": "The goal of this line",
            }
        }
    return {
        "payload": {
            "action": "emit_report",
            "rule_id": request["charter"]["follow_up_rules"][-1]["id"],
            "source_report_id": request["report"]["report_id"],
            "rationale": "The question has an approved report",
        }
    }


def main():
    request = json.load(sys.stdin)
    url = sys.argv[1] if len(sys.argv) > 1 else None
    if request["step"] == "write":
        answer = write(request, url)
    elif request["step"] == "review":
        answer = review(request)
    else:
        answer = decide(request)
    json.dump({"ok": True, **answer, "metrics": METRICS}, sys.stdout)


if __name__ == "__main__":
    main()
