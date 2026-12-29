#!/usr/bin/env python3
"""Offline stdlib mock worker demonstrating CrossCheck's write/review/decide protocol.

Reads a single JSON object from stdin and writes a single JSON response to stdout.
Optionally set MOCK_FETCH_URL to make the writer request a URL fetch before submitting.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any


def _metrics(tokens_out: int = 50) -> dict[str, Any]:
    return {
        "tokens_in": 120,
        "tokens_out": tokens_out,
        "tokens_cached": 0,
        "cost_usd": 0.001,
        "adapter": "mock_worker",
        "model": "mock-1",
    }


def handle_write(req: dict[str, Any]) -> dict[str, Any]:
    sources = req.get("sources") or []
    fetch_url = os.environ.get("MOCK_FETCH_URL")
    if not sources and fetch_url:
        return {"ok": True, "fetch_urls": [fetch_url], "metrics": _metrics(20)}

    task = req["task"]
    findings: list[dict[str, Any]] = []
    if sources:
        src = sources[0]
        raw_text = " ".join(src["text"].split())
        quote = raw_text[:60].strip()
        if len(quote) >= 12 and "[REDACTED]" not in quote and "[TRUNCATED]" not in quote:
            findings.append(
                {
                    "id": "f1",
                    "claim": f"Source {src['source_id']} confirms key details for: {task['question']}",
                    "mark": "sourced",
                    "load_bearing": True,
                    "source_id": src["source_id"],
                    "read_date": "2026-01-01",
                    "quote": quote,
                }
            )
    if not findings:
        findings.append(
            {
                "id": "f1",
                "claim": f"Preliminary hypothesis regarding: {task['question']}",
                "mark": "guess",
                "load_bearing": True,
            }
        )

    return {
        "ok": True,
        "changed": True,
        "payload": {
            "question": task["question"],
            "answer": f"Answered question: {task['question']}",
            "findings": findings,
            "confidence": "medium" if findings[0]["mark"] == "sourced" else "low",
            "confidence_why": "Grounded in fetched source." if findings[0]["mark"] == "sourced" else "Hypothesis only.",
            "not_found": [],
            "next_task": "none needed",
        },
        "metrics": _metrics(80),
    }


def handle_review(req: dict[str, Any]) -> dict[str, Any]:
    report = req["report"]
    checks = [
        {"finding_id": f["id"], "verdict": "holds", "note": "Verified against saved source."}
        for f in report["findings"]
    ]
    return {
        "ok": True,
        "payload": {
            "checks": checks,
            "counter_search_note": "Checked for counter-evidence in available sources; none found.",
            "overall_note": "Findings match the saved evidence.",
            "contradicts_reports": [],
        },
        "metrics": _metrics(40),
    }


def handle_decide(req: dict[str, Any]) -> dict[str, Any]:
    report = req.get("report")
    line = req["line"]
    if report is None:
        return {
            "ok": True,
            "payload": {
                "action": "follow_up",
                "rule_id": "goal",
                "source_report_id": None,
                "rationale": "Start initial investigation toward the line goal.",
                "found_new": True,
                "question": f"Investigate primary evidence for: {line['goal']}",
                "decision_for": line["goal"],
            },
            "metrics": _metrics(35),
        }

    return {
        "ok": True,
        "payload": {
            "action": "emit_report",
            "rule_id": req["charter"]["follow_up_rules"][0]["id"],
            "source_report_id": report["report_id"],
            "rationale": "Sufficient verified evidence gathered to emit the final brief.",
            "found_new": True,
            "title": line["title"],
        },
        "metrics": _metrics(35),
    }


def main() -> int:
    req = json.load(sys.stdin)
    step = req.get("step")
    if step == "write":
        resp = handle_write(req)
    elif step == "review":
        resp = handle_review(req)
    elif step == "decide":
        resp = handle_decide(req)
    else:
        resp = {"ok": False, "error": f"Unknown step: {step!r}"}
    json.dump(resp, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
