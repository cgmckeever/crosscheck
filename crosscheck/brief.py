"""The final hand-off: a short brief in Markdown plus the same data as JSON."""

import json

from . import metrics
from .fetcher import read_saved_copy
from .findings import STRENGTH, effective_strengths
from .reports import finding_lines, normalize
from .reviews import latest_review
from .validate import Refusal

_MARK = {strength: mark for mark, strength in STRENGTH.items()}


def _intact(store, source):
    try:
        read_saved_copy(store, source)
        return True
    except Refusal:
        return False


def build(store, line, title):
    line_id = line["line_id"]
    findings, unknowns, cited = [], [], set()
    for row in store.all(
        "SELECT * FROM reports WHERE line_id = ? AND status = 'approved' ORDER BY seq", line_id
    ):
        body = json.loads(row["body"])
        strengths = effective_strengths(body["findings"])
        checks = json.loads(latest_review(store, row["report_id"])["body"])["checks"]
        verdicts = {c["finding_id"]: c["verdict"] for c in checks}
        for f in body["findings"]:
            findings.append({"report_id": row["report_id"], "question": body["question"], **f,
                             "effective_mark": _MARK[strengths[f["id"]]],
                             "verdict": verdicts.get(f["id"], "unchecked")})
            if f["mark"] == "sourced":
                cited.add(f["source_id"])
        unknowns += body["not_found"]
    synthesis = store.one(
        "SELECT body FROM syntheses WHERE line_id = ? ORDER BY seq DESC LIMIT 1", line_id)
    if synthesis:
        unknowns += json.loads(synthesis["body"])["unknowns"]
    sources = [
        {"source_id": s["source_id"], "url": s["url"], "final_url": s["final_url"],
         "sha256": s["sha256"], "truncated": bool(s["truncated"]), "fetched_at": s["fetched_at"],
         "file_path": str(store.source_path(s["source_id"])), "intact": _intact(store, s)}
        for s in store.all("SELECT * FROM sources WHERE line_id = ? ORDER BY seq", line_id)
        if s["source_id"] in cited
    ]
    forked = [dict(r) for r in store.all(
        "SELECT line_id, title, goal, status FROM lines WHERE parent_line_id = ? ORDER BY seq",
        line_id)]
    return {"line_id": line_id, "title": title, "findings": findings, "sources": sources,
            "unknowns": list(dict.fromkeys(unknowns)), "forked_lines": forked,
            "metrics": metrics.summary(store, line_id)}


def render(data, goal, stamp):
    out = [f"# {normalize(data['title'])}", "", f"- Line: `{data['line_id']}`",
           f"- Goal: {normalize(goal)}", f"- Written: {stamp}", "", "## Findings"]
    report_id = None
    for f in data["findings"]:
        if f["report_id"] != report_id:
            report_id = f["report_id"]
            out += ["", f"### {normalize(f['question'])}", "", f"Report `{report_id}`", ""]
        out += finding_lines(f)
        note = f"  - Reviewer: {f['verdict']}"
        if f["effective_mark"] != f["mark"]:
            note += f"; no stronger than a {f['effective_mark']}"
        out.append(note)
    out += ["", "## Sources", ""]
    out += [f"- `{s['source_id']}` {normalize(s['final_url'])} (sha256 `{s['sha256']}`"
            + ("" if s["intact"] else ", SAVED COPY CHANGED OR MISSING") + ")"
            for s in data["sources"]] or ["- None."]
    out += ["", "## Unknowns", ""]
    out += [f"- {normalize(u)}" for u in data["unknowns"]] or ["- None listed."]
    out += ["", "## Forked lines", ""]
    out += [f"- {normalize(c['title'])} (`{c['line_id']}`, {c['status']})"
            for c in data["forked_lines"]] or ["- None."]
    totals = data["metrics"]["totals"]
    cost = "unknown" if totals["cost_usd"] is None else f"${totals['cost_usd']:.4f}"
    out += ["", "## Effort", "",
            f"- Reports approved: {totals['reports_approved']},"
            f" returned: {totals['reports_returned']}, rounds: {totals['rounds']}",
            f"- Output tokens: {totals['tokens_out']}, cost: {cost},"
            f" worker time: {totals['duration_ms']} ms", ""]
    return "\n".join(out)


def write(store, line, title):
    """Write both files inside store.tx(). Returns the Markdown path."""
    data = build(store, line, title)
    path = store.report_path(f"{line['line_id']}-brief")
    store.write_file(path, render(data, line["goal"], store.stamp()).encode("utf-8"))
    store.write_file(path.with_suffix(".json"),
                     (json.dumps(data, indent=2, allow_nan=False) + "\n").encode("utf-8"))
    return path
