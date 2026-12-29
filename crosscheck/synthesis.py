"""Synthesis: roll up approved reports without strengthening any claim."""

import json
from datetime import datetime
from typing import NamedTuple

from .clock import format_utc
from .errors import CrossCheckError
from .evidence import STRENGTH, Basis, origin_groups, trace
from .reviews import normalize_identity
from .schema import choice, load_json_object, objects, strings, text
from .store import Store, new_id


class ApprovedReport(NamedTuple):
    author: str
    basis: dict[str, Basis]
    verdicts: dict[str, str]


def _validate(data: dict) -> dict:
    agreements: dict[str, dict] = {}
    for position, raw in enumerate(objects(data, "agreements", "synthesis"), start=1):
        item_id = text(raw, "id", f"agreement #{position}")
        where = f"agreement {item_id}"
        if item_id in agreements:
            raise CrossCheckError(f"duplicate agreement id: {item_id}")
        agreements[item_id] = {
            "id": item_id,
            "claim": text(raw, "claim", where),
            "mark": choice(raw, "mark", tuple(STRENGTH), where),
            "refs": _refs(raw, where),
        }
    contradictions = []
    for position, raw in enumerate(objects(data, "contradictions", "synthesis"), start=1):
        where = f"contradiction #{position}"
        contradictions.append({"claim": text(raw, "claim", where), "refs": _refs(raw, where)})
    return {
        "agreements": list(agreements.values()),
        "contradictions": contradictions,
        "unknowns": strings(data, "unknowns", "synthesis"),
        "next_task": text(data, "next_task", "synthesis"),
    }


def _refs(raw: dict, where: str) -> list[dict]:
    refs = [
        {key: text(ref, key, f"{where}: ref") for key in ("report_id", "finding_id")}
        for ref in objects(raw, "refs", where)
    ]
    if not refs:
        raise CrossCheckError(f"{where}: `refs` must not be empty")
    return refs


def _approved_reports(store: Store, line_id: str) -> dict[str, ApprovedReport]:
    # A report is approved by its latest review, after which it takes no more.
    rows = store.conn.execute(
        "SELECT report_id, reports.author, reports.body_json AS report,"
        " reviews.body_json AS review FROM reports JOIN tasks USING (task_id)"
        " JOIN reviews USING (report_id) WHERE line_id = ?"
        " AND reports.status = 'approved' AND reviews.report_status = 'approved'", (line_id,)
    )
    return {
        row["report_id"]: ApprovedReport(
            normalize_identity(row["author"]),
            trace(json.loads(row["report"])["findings"]),
            {c["finding_id"]: c["verdict"] for c in json.loads(row["review"])["checks"]},
        )
        for row in rows
    }


def _resolve(ref: dict, reports: dict[str, ApprovedReport]) -> Basis:
    report_id, finding_id = ref["report_id"], ref["finding_id"]
    if report_id not in reports:
        raise CrossCheckError(f"ref: {report_id} is not an approved report in this line")
    report = reports[report_id]
    if finding_id not in report.basis:
        raise CrossCheckError(f"ref: report {report_id} has no finding {finding_id}")
    verdict = report.verdicts.get(finding_id, "unchecked")
    if verdict != "holds":
        raise CrossCheckError(
            f"ref: finding {finding_id} of {report_id} is {verdict}; only `holds` can be used"
        )
    return report.basis[finding_id]


def synth_submit(
    store: Store, now: datetime, *, line_id: str, author: str, synth_file: str,
) -> dict:
    synthesis = _validate(load_json_object(synth_file))
    author = author.strip()
    if not author:
        raise CrossCheckError("--author must not be empty")
    synth_id = new_id("synth")
    with store.transaction():
        store.get_line(line_id)
        reports = _approved_reports(store, line_id)
        origins = origin_groups(store.conn, line_id)
        independent_sources = {}
        for item in synthesis["agreements"]:
            basis = [_resolve(ref, reports) for ref in item["refs"]]
            weakest = min(entry.strength for entry in basis)
            if STRENGTH[item["mark"]] > weakest:
                allowed = next(mark for mark, value in STRENGTH.items() if value == weakest)
                raise CrossCheckError(
                    f"agreement {item['id']}: marked {item['mark']}, but its refs only"
                    f" support {allowed}"
                )
            independent_sources[item["id"]] = len(
                {origins[source_id] for entry in basis for source_id in entry.source_ids}
            )
        for item in synthesis["contradictions"]:
            for ref in item["refs"]:
                _resolve(ref, reports)

        cited = {
            reports[ref["report_id"]].author
            for item in synthesis["agreements"] + synthesis["contradictions"]
            for ref in item["refs"]
        }
        overlapping = sorted(cited & {normalize_identity(author)})
        store.conn.execute(
            "INSERT INTO syntheses (synth_id, line_id, author, body_json,"
            " independent_sources_json, overlapping_authors_json, last_review_seq, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, (SELECT coalesce(max(seq), 0) FROM reviews), ?)",
            (synth_id, line_id, author, json.dumps(synthesis), json.dumps(independent_sources),
             json.dumps(overlapping), format_utc(now)),
        )
    return {
        "synth_id": synth_id,
        "line_id": line_id,
        "independent_sources": independent_sources,
        "independent_author": not overlapping,
        "overlapping_authors": overlapping,
    }


def synth_due(store: Store, line_id: str, threshold: int) -> dict:
    store.get_line(line_id)
    # Each row is one report's approval. Its contradicted ids are already distinct.
    rows = store.conn.execute(
        "SELECT reviews.body_json FROM reviews JOIN reports USING (report_id)"
        " JOIN tasks USING (task_id) WHERE line_id = ? AND report_status = 'approved'"
        " AND reviews.seq > (SELECT coalesce(max(last_review_seq), 0) FROM syntheses"
        " WHERE line_id = ?)", (line_id, line_id)
    ).fetchall()
    contradictions = sum(len(json.loads(row["body_json"])["contradicts_reports"]) for row in rows)
    reasons = []
    if len(rows) >= threshold:
        reasons.append("threshold_reached")
    if contradictions:
        reasons.append("contradiction_flagged")
    return {
        "line_id": line_id,
        "due": bool(reasons),
        "reasons": reasons,
        "approved_since_last": len(rows),
        "contradictions_since_last": contradictions,
    }
