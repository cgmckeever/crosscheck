"""The closing brief of a line: every approved finding with its receipts."""

import json

from .evidence import STRENGTH, trace
from .metrics import metrics
from .reports import block, inline
from .store import Store


def build_brief(store: Store, line_id: str, title: str) -> dict:
    """Collect the brief's data from the line's approved reports."""
    rows = store.conn.execute(
        "SELECT report_id, reports.body_json AS report, reviews.body_json AS review"
        " FROM reports JOIN tasks USING (task_id) JOIN reviews USING (report_id)"
        " WHERE line_id = ? AND reports.status = 'approved'"
        " AND reviews.report_status = 'approved' ORDER BY reports.seq", (line_id,)
    ).fetchall()
    marks = {strength: mark for mark, strength in STRENGTH.items()}
    findings, unknowns = [], []
    for row in rows:
        report = json.loads(row["report"])
        verdicts = {c["finding_id"]: c["verdict"] for c in json.loads(row["review"])["checks"]}
        basis = trace(report["findings"])
        for finding in report["findings"]:
            findings.append({
                "report_id": row["report_id"],
                **finding,
                "effective_mark": marks[basis[finding["id"]].strength],
                "verdict": verdicts.get(finding["id"], "unchecked"),
            })
        unknowns += report["not_found"]
    synthesis = store.conn.execute(
        "SELECT body_json FROM syntheses WHERE line_id = ? ORDER BY seq DESC LIMIT 1", (line_id,)
    ).fetchone()
    if synthesis:
        unknowns += json.loads(synthesis["body_json"])["unknowns"]

    cited = {finding["source_id"] for finding in findings if finding["mark"] == "sourced"}
    sources = [
        {**dict(row), "truncated": bool(row["truncated"]),
         "file_path": str(store.source_path(row["source_id"]))}
        for row in store.conn.execute(
            "SELECT source_id, url, final_url, sha256, truncated, fetched_at"
            " FROM sources JOIN tasks USING (task_id) WHERE line_id = ? ORDER BY sources.seq",
            (line_id,))
        if row["source_id"] in cited
    ]
    forks = store.conn.execute(
        "SELECT line_id, title, status FROM lines WHERE parent_line_id = ? ORDER BY seq",
        (line_id,)
    )
    return {
        "line_id": line_id,
        "title": title,
        "findings": findings,
        "sources": sources,
        "unknowns": list(dict.fromkeys(unknowns)),
        "forked_lines": [dict(row) for row in forks],
        "metrics": metrics(store, line_id)["totals"],
    }


def render_brief(brief: dict, *, goal: str, rationale: str, created_at: str) -> str:
    out = [
        f"# {inline(brief['title'])}",
        "",
        f"- Line: {brief['line_id']}",
        f"- Goal: {inline(goal)}",
        f"- Finished: {created_at}",
        f"- Why it finished: {inline(rationale)}",
        "",
        "## Findings",
    ]
    for finding in brief["findings"]:
        label = finding["mark"]
        if finding["effective_mark"] != label:
            label += f", rests on a {finding['effective_mark']}"
        weight = ", load-bearing" if finding["load_bearing"] else ""
        out += [
            "",
            f"### {inline(finding['claim'])}",
            "",
            f"{label}{weight}. Reviewer verdict: {finding['verdict']}."
            f" ({finding['report_id']}, {inline(finding['id'])})",
        ]
        if finding["mark"] == "sourced":
            out += ["", *block(" ".join(finding["quote"].split())), "",
                    f"Source: {finding['source_id']}, read {finding['read_date']}"]
        elif finding["mark"] == "derived":
            parents = ", ".join(inline(parent) for parent in finding["derived_from"])
            out += ["", f"Derived from {parents}: {inline(finding['derivation'])}"]
    out += ["", "## Sources", ""]
    out += [
        f"- {source['source_id']}: {inline(source['final_url'])}, fetched"
        f" {source['fetched_at']}, SHA-256 {source['sha256']}"
        for source in brief["sources"]
    ] or ["None cited."]
    out += ["", "## Unknowns", ""]
    out += [f"- {inline(item)}" for item in brief["unknowns"]] or ["Nothing listed."]
    out += ["", "## Forked lines", ""]
    out += [
        f"- {inline(fork['title'])} ({fork['line_id']}, {fork['status']})"
        for fork in brief["forked_lines"]
    ] or ["None."]
    totals = brief["metrics"]
    cost = "unknown" if totals["cost_usd"] is None else f"${totals['cost_usd']:.4f}"
    out += [
        "", "## Effort", "",
        f"{totals['reports_approved']} reports approved, {totals['reports_returned']} returned,"
        f" {totals['rounds']} rounds. {totals['tokens_in']} tokens in,"
        f" {totals['tokens_out']} out. Reported cost: {cost}.",
        "",
    ]
    return "\n".join(out)
