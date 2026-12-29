"""Rollups over approved reports. A guess stays a guess."""

import json

from . import validate as v
from .findings import STRENGTH, effective_strengths, source_leaves
from .reviews import latest_review, line_origins
from .store import new_id
from .validate import Refusal


def _marks(store, line_id):
    """Insertion-order high-water marks left by the latest synthesis."""
    row = store.one(
        "SELECT last_report_seq, last_contradiction_seq FROM syntheses WHERE line_id = ?"
        " ORDER BY seq DESC LIMIT 1", line_id)
    return tuple(row) if row else (0, 0)


def due(store, line_id, threshold):
    v.integer(threshold, "--threshold", 1)
    store.line(line_id)
    last_report, last_contradiction = _marks(store, line_id)
    approved = store.one(
        "SELECT COUNT(*) AS n FROM reports WHERE line_id = ? AND status = 'approved' AND seq > ?",
        line_id, last_report)["n"]
    contradictions = store.one(
        "SELECT COUNT(*) AS n FROM contradictions WHERE line_id = ? AND seq > ?",
        line_id, last_contradiction)["n"]
    reasons = []
    if approved >= threshold:
        reasons.append("threshold_reached")
    if contradictions:
        reasons.append("contradiction_flagged")
    return {"line_id": line_id, "due": bool(reasons), "reasons": reasons,
            "approved_since_last": approved, "contradictions_since_last": contradictions}


class _Reports:
    """Approved reports of one line, loaded once and checked per reference."""

    def __init__(self, store, line_id):
        self.store, self.line_id, self.cache = store, line_id, {}

    def load(self, report_id, where):
        if report_id not in self.cache:
            row = self.store.one(
                "SELECT * FROM reports WHERE report_id = ? AND line_id = ?"
                " AND status = 'approved'", report_id, self.line_id)
            if row is None:
                raise Refusal(f"{where}: {report_id} is not an approved report in this line")
            findings = json.loads(row["body"])["findings"]
            checks = json.loads(latest_review(self.store, report_id)["body"])["checks"]
            self.cache[report_id] = {
                "author": row["author"], "strength": effective_strengths(findings),
                "leaves": source_leaves(findings),
                "verdicts": {c["finding_id"]: c["verdict"] for c in checks},
            }
        return self.cache[report_id]

    def refs(self, raw, where):
        """Validate refs; every one must have been reviewed as `holds`."""
        refs = []
        for i, ref in enumerate(v.items(raw, f"{where}.refs", non_empty=True)):
            ref = v.as_object(ref, f"{where}.refs[{i}]")
            report_id = v.text(ref.get("report_id"), f"{where}.refs[{i}].report_id")
            finding_id = v.text(ref.get("finding_id"), f"{where}.refs[{i}].finding_id")
            report = self.load(report_id, where)
            if finding_id not in report["strength"]:
                raise Refusal(f"{where}: {report_id} has no finding {finding_id}")
            verdict = report["verdicts"].get(finding_id, "unchecked")
            if verdict != "holds":
                raise Refusal(f"{where}: {report_id}/{finding_id} was reviewed as {verdict},"
                              " not holds")
            refs.append({"report_id": report_id, "finding_id": finding_id})
        return refs


def submit(store, line_id, author, raw):
    v.text(author, "--author")
    raw = v.as_object(raw, "synthesis")
    with store.tx() as db:
        store.line(line_id)
        reports, origins = _Reports(store, line_id), line_origins(store, line_id)
        agreements, independent = [], {}
        for i, item in enumerate(v.items(raw.get("agreements"), "agreements")):
            where = f"agreements[{i}]"
            item = v.as_object(item, where)
            item_id = v.text(item.get("id"), f"{where}.id")
            if item_id in independent:
                raise Refusal(f"duplicate agreement id: {item_id}")
            claim = v.text(item.get("claim"), f"{where}.claim")
            mark = v.choice(item.get("mark"), tuple(STRENGTH), f"{where}.mark")
            refs = reports.refs(item.get("refs"), where)
            loaded = [(reports.cache[r["report_id"]], r["finding_id"]) for r in refs]
            ceiling = min(report["strength"][f] for report, f in loaded)
            if STRENGTH[mark] > ceiling:
                allowed = next(m for m, s in STRENGTH.items() if s == ceiling)
                raise Refusal(f"{where}: marked {mark}, but its references only support {allowed}")
            leaves = set().union(*(report["leaves"][f] for report, f in loaded))
            independent[item_id] = len({origins[s] for s in leaves})
            agreements.append({"id": item_id, "claim": claim, "mark": mark, "refs": refs})
        contradictions = []
        for i, item in enumerate(v.items(raw.get("contradictions"), "contradictions")):
            where = f"contradictions[{i}]"
            item = v.as_object(item, where)
            contradictions.append({"claim": v.text(item.get("claim"), f"{where}.claim"),
                                   "refs": reports.refs(item.get("refs"), where)})
        body = {"agreements": agreements, "contradictions": contradictions,
                "unknowns": v.text_list(raw.get("unknowns"), "unknowns"),
                "next_task": v.text(raw.get("next_task"), "next_task")}
        me = v.identity(author)
        overlapping = [me] if me in {v.identity(r["author"]) for r in reports.cache.values()} else []
        synth_id = new_id("syn")
        db.execute(
            "INSERT INTO syntheses (synth_id, line_id, author, body, independent_sources,"
            " last_report_seq, last_contradiction_seq, created_at) VALUES (?,?,?,?,?,"
            " (SELECT COALESCE(MAX(seq), 0) FROM reports),"
            " (SELECT COALESCE(MAX(seq), 0) FROM contradictions), ?)",
            (synth_id, line_id, author.strip(), json.dumps(body), json.dumps(independent),
             store.stamp()))
    return {"synth_id": synth_id, "line_id": line_id, "independent_sources": independent,
            "independent_author": not overlapping, "overlapping_authors": overlapping}


def register(cli):
    p = cli.command("synth due", lambda s, a: due(s, a.line_id, a.threshold),
                    "is a synthesis due on this line?")
    p.add_argument("line_id")
    p.add_argument("--threshold", type=int, default=3, metavar="N")
    p = cli.command("synth submit",
                    lambda s, a: submit(s, a.line_id, a.author, v.load_json_file(a.file)),
                    "submit a synthesis over approved reports")
    p.add_argument("line_id")
    p.add_argument("file", metavar="synth.json")
    p.add_argument("--author", required=True)
