"""Epic 2: Epistemic synthesis, effective strength non-inflation, and shared-source deduplication."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import new_id, require_line
from crosscheck.errors import CrossCheckError
from crosscheck.reviews import build_line_origin_groups

MARK_STRENGTH: dict[str, int] = {
    "guess": 0,
    "derived": 1,
    "sourced": 2,
}


def check_synth_due(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    threshold: int = 3,
) -> dict[str, Any]:
    require_line(conn, line_id)
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 1:
        raise CrossCheckError("'--threshold' must be an integer >= 1.")

    latest_synth = conn.execute(
        """
        SELECT last_review_seq, last_contradiction_seq
        FROM syntheses
        WHERE line_id = ?
        ORDER BY seq DESC LIMIT 1
        """,
        (line_id,),
    ).fetchone()
    cutoff_rev = int(latest_synth["last_review_seq"]) if latest_synth else 0
    cutoff_con = int(latest_synth["last_contradiction_seq"]) if latest_synth else 0

    approved_since = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM reports
        WHERE line_id = ? AND status = 'approved'
          AND COALESCE(approved_review_seq, 0) > ?
        """,
        (line_id, cutoff_rev),
    ).fetchone()["cnt"]

    contradictions_since = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM (
            SELECT DISTINCT report_id, contradicted_report_id
            FROM report_contradictions
            WHERE line_id = ? AND seq > ?
        )
        """,
        (line_id, cutoff_con),
    ).fetchone()["cnt"]

    reasons: list[str] = []
    if approved_since >= threshold:
        reasons.append("threshold_reached")
    if contradictions_since >= 1:
        reasons.append("contradiction_flagged")

    return {
        "line_id": line_id,
        "due": len(reasons) > 0,
        "reasons": reasons,
        "approved_since_last": int(approved_since),
        "contradictions_since_last": int(contradictions_since),
    }


def _compute_effective_strength(
    finding_id: str,
    findings_by_id: dict[str, dict[str, Any]],
    memo: dict[str, int],
) -> int:
    if finding_id in memo:
        return memo[finding_id]
    f = findings_by_id[finding_id]
    mark = f["mark"]
    if mark == "guess":
        val = 0
    elif mark == "sourced":
        val = 2
    elif mark == "derived":
        deps = f.get("derived_from", [])
        if not deps:
            val = 0
        else:
            dep_min = min(
                _compute_effective_strength(d, findings_by_id, memo)
                for d in deps
            )
            val = min(1, dep_min)
    else:
        val = 0
    memo[finding_id] = val
    return val


def _collect_leaf_sources(
    finding_id: str,
    findings_by_id: dict[str, dict[str, Any]],
    visited: set[str],
) -> set[str]:
    if finding_id in visited:
        return set()
    visited.add(finding_id)
    f = findings_by_id[finding_id]
    if f["mark"] == "sourced":
        return {f["source_id"]}
    if f["mark"] == "derived":
        out: set[str] = set()
        for dep in f.get("derived_from", []):
            out.update(_collect_leaf_sources(dep, findings_by_id, visited))
        return out
    return set()


def submit_synth_data(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    author: str,
    payload: Any,
    now: datetime,
) -> dict[str, Any]:
    require_line(conn, line_id)
    if not isinstance(author, str) or not author.strip():
        raise CrossCheckError("'--author' must be a non-empty string.")
    clean_author = author.strip()
    norm_author = clean_author.lower()

    if not isinstance(payload, dict):
        raise CrossCheckError("Synthesis JSON must be an object.")

    agreements_raw = payload.get("agreements")
    if not isinstance(agreements_raw, list):
        raise CrossCheckError("Synthesis JSON: 'agreements' must be a list.")

    contradictions_raw = payload.get("contradictions")
    if not isinstance(contradictions_raw, list):
        raise CrossCheckError("Synthesis JSON: 'contradictions' must be a list.")

    unknowns = payload.get("unknowns")
    if not isinstance(unknowns, list) or not all(isinstance(x, str) for x in unknowns):
        raise CrossCheckError("Synthesis JSON: 'unknowns' must be a list of strings.")

    next_task = payload.get("next_task")
    if not isinstance(next_task, str) or not next_task.strip():
        raise CrossCheckError("Synthesis JSON: 'next_task' must be a non-empty string.")

    # Cache loaded approved reports, their findings, and latest review verdicts
    report_cache: dict[str, dict[str, Any]] = {}

    def load_approved_report(report_id: str) -> dict[str, Any]:
        if report_id in report_cache:
            return report_cache[report_id]
        rrow = conn.execute(
            "SELECT * FROM reports WHERE report_id = ?",
            (report_id,),
        ).fetchone()
        if rrow is None:
            raise CrossCheckError(f"Synthesis ref: unknown report_id '{report_id}'.")
        if rrow["line_id"] != line_id:
            raise CrossCheckError(
                f"Synthesis ref: report '{report_id}' belongs to line '{rrow['line_id']}', not '{line_id}'."
            )
        if rrow["status"] != "approved":
            raise CrossCheckError(
                f"Synthesis ref: report '{report_id}' is not approved (status='{rrow['status']}')."
            )
        rev = conn.execute(
            "SELECT checks_json FROM reviews WHERE report_id = ? ORDER BY seq DESC LIMIT 1",
            (report_id,),
        ).fetchone()
        if rev is None:
            raise CrossCheckError(
                f"Synthesis ref: approved report '{report_id}' has no review record."
            )
        verdicts = {c["finding_id"]: c["verdict"] for c in json.loads(rev["checks_json"])}
        findings_list = json.loads(rrow["findings_json"])
        findings_by_id = {f["id"]: f for f in findings_list}
        info = {
            "author_norm": rrow["author"].strip().lower(),
            "findings_by_id": findings_by_id,
            "verdicts": verdicts,
            "strength_memo": {},
        }
        report_cache[report_id] = info
        return info

    def validate_ref(ref: Any, ctx: str) -> tuple[str, str]:
        if not isinstance(ref, dict):
            raise CrossCheckError(f"{ctx}: ref must be an object with 'report_id' and 'finding_id'.")
        rid = ref.get("report_id")
        fid = ref.get("finding_id")
        if not isinstance(rid, str) or not rid.strip():
            raise CrossCheckError(f"{ctx}: ref 'report_id' must be a non-empty string.")
        if not isinstance(fid, str) or not fid.strip():
            raise CrossCheckError(f"{ctx}: ref 'finding_id' must be a non-empty string.")
        rid = rid.strip()
        fid = fid.strip()
        info = load_approved_report(rid)
        if fid not in info["findings_by_id"]:
            raise CrossCheckError(f"{ctx}: finding '{fid}' does not exist in report '{rid}'.")
        verdict = info["verdicts"].get(fid)
        if verdict != "holds":
            raise CrossCheckError(
                f"{ctx}: finding '{fid}' in report '{rid}' has review verdict '{verdict}' "
                "(only 'holds' findings may be referenced in synthesis)."
            )
        return rid, fid

    uf = build_line_origin_groups(conn, line_id)
    independent_sources: dict[str, int] = {}
    referenced_report_ids: set[str] = set()
    seen_agreement_ids: set[str] = set()
    normalized_agreements: list[dict[str, Any]] = []

    for idx, ag in enumerate(agreements_raw):
        ctx = f"agreements[{idx}]"
        if not isinstance(ag, dict):
            raise CrossCheckError(f"{ctx} must be an object.")
        aid = ag.get("id")
        if not isinstance(aid, str) or not aid.strip():
            raise CrossCheckError(f"{ctx}: 'id' must be a non-empty string.")
        aid = aid.strip()
        if aid in seen_agreement_ids:
            raise CrossCheckError(f"Duplicate agreement id '{aid}'.")
        seen_agreement_ids.add(aid)

        claim = ag.get("claim")
        if not isinstance(claim, str) or not claim.strip():
            raise CrossCheckError(f"{ctx}: 'claim' must be a non-empty string.")

        mark = ag.get("mark")
        if not isinstance(mark, str) or mark not in MARK_STRENGTH:
            raise CrossCheckError(f"{ctx}: 'mark' must be one of: sourced, derived, guess.")

        refs = ag.get("refs")
        if not isinstance(refs, list) or len(refs) == 0:
            raise CrossCheckError(f"{ctx}: 'refs' must be a non-empty list.")

        ref_strengths: list[int] = []
        leaf_source_ids: set[str] = set()
        clean_refs: list[dict[str, str]] = []
        for ridx, ref in enumerate(refs):
            rid, fid = validate_ref(ref, f"{ctx}.refs[{ridx}]")
            referenced_report_ids.add(rid)
            info = report_cache[rid]
            eff = _compute_effective_strength(fid, info["findings_by_id"], info["strength_memo"])
            ref_strengths.append(eff)
            leaf_source_ids.update(_collect_leaf_sources(fid, info["findings_by_id"], set()))
            clean_refs.append({"report_id": rid, "finding_id": fid})

        min_strength = min(ref_strengths)
        if MARK_STRENGTH[mark] > min_strength:
            raise CrossCheckError(
                f"{ctx} ('{aid}'): epistemic inflation refused — claimed mark '{mark}' "
                f"(strength {MARK_STRENGTH[mark]}) exceeds minimum referenced effective strength "
                f"{min_strength}."
            )

        distinct_origins = {uf.find(sid) for sid in leaf_source_ids}
        independent_sources[aid] = len(distinct_origins)
        normalized_agreements.append(
            {"id": aid, "claim": claim.strip(), "mark": mark, "refs": clean_refs}
        )

    normalized_contradictions: list[dict[str, Any]] = []
    for idx, con in enumerate(contradictions_raw):
        ctx = f"contradictions[{idx}]"
        if not isinstance(con, dict):
            raise CrossCheckError(f"{ctx} must be an object.")
        claim = con.get("claim")
        if not isinstance(claim, str) or not claim.strip():
            raise CrossCheckError(f"{ctx}: 'claim' must be a non-empty string.")
        refs = con.get("refs")
        if not isinstance(refs, list):
            raise CrossCheckError(f"{ctx}: 'refs' must be a list.")
        clean_refs = []
        for ridx, ref in enumerate(refs):
            rid, fid = validate_ref(ref, f"{ctx}.refs[{ridx}]")
            referenced_report_ids.add(rid)
            clean_refs.append({"report_id": rid, "finding_id": fid})
        normalized_contradictions.append({"claim": claim.strip(), "refs": clean_refs})

    overlapping_set = {
        report_cache[rid]["author_norm"]
        for rid in referenced_report_ids
        if report_cache[rid]["author_norm"] == norm_author
    }
    overlapping_authors = sorted(overlapping_set)
    independent_author = len(overlapping_authors) == 0

    max_rev_seq = conn.execute(
        """
        SELECT COALESCE(MAX(seq), 0) AS m
        FROM reviews
        WHERE line_id = ? AND report_status = 'approved'
        """,
        (line_id,),
    ).fetchone()["m"]
    max_con_seq = conn.execute(
        """
        SELECT COALESCE(MAX(seq), 0) AS m
        FROM report_contradictions
        WHERE line_id = ?
        """,
        (line_id,),
    ).fetchone()["m"]

    synth_id = new_id("syn")
    ts = format_timestamp(now)
    conn.execute(
        """
        INSERT INTO syntheses (
            synth_id, line_id, author,
            agreements_json, contradictions_json, unknowns_json, next_task,
            independent_sources_json, independent_author, overlapping_authors_json,
            last_review_seq, last_contradiction_seq, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            synth_id,
            line_id,
            clean_author,
            json.dumps(normalized_agreements),
            json.dumps(normalized_contradictions),
            json.dumps(unknowns),
            next_task.strip(),
            json.dumps(independent_sources),
            1 if independent_author else 0,
            json.dumps(overlapping_authors),
            int(max_rev_seq),
            int(max_con_seq),
            ts,
        ),
    )
    conn.commit()

    return {
        "synth_id": synth_id,
        "line_id": line_id,
        "independent_sources": independent_sources,
        "independent_author": independent_author,
        "overlapping_authors": overlapping_authors,
    }


def submit_synth_file(
    conn: sqlite3.Connection,
    *,
    line_id: str,
    author: str,
    synth_json_path: str,
    now: datetime,
) -> dict[str, Any]:
    path = Path(synth_json_path)
    if not path.is_file():
        raise CrossCheckError(f"Synthesis JSON file not found: '{synth_json_path}'.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CrossCheckError(f"Failed to parse synthesis JSON '{synth_json_path}': {exc}") from exc
    return submit_synth_data(
        conn,
        line_id=line_id,
        author=author,
        payload=data,
        now=now,
    )
