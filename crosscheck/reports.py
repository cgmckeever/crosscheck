"""Report schema validation, mechanical quote checks and Markdown rendering."""

import graphlib
import hashlib
import re
from datetime import date
from pathlib import Path

from .errors import CrossCheckError
from .schema import choice, strings, text
from .scrub import REDACTED, TRUNCATED

MARKS = ("sourced", "derived", "guess")
CONFIDENCE_LEVELS = ("low", "medium", "high")
MIN_QUOTE_CHARS = 12


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def validate_report(data: dict, sources: dict[str, tuple[Path, str]]) -> dict:
    """Check a report against its task's sources, `{source_id: (path, sha256)}`.

    Returns only the recognized fields, so nothing unchecked (say, a quote
    attached to a guess) is stored or rendered next to verified content.
    """
    report = {key: text(data, key, "report") for key in ("question", "answer")}
    raw_findings = data.get("findings")
    if not isinstance(raw_findings, list) or not raw_findings:
        raise CrossCheckError("report: `findings` must be a non-empty list")
    report["confidence"] = choice(data, "confidence", CONFIDENCE_LEVELS, "report")
    report["confidence_why"] = text(data, "confidence_why", "report")
    report["not_found"] = strings(data, "not_found", "report")
    report["next_task"] = text(data, "next_task", "report")

    findings: dict[str, dict] = {}
    for position, raw in enumerate(raw_findings, start=1):
        if not isinstance(raw, dict):
            raise CrossCheckError(f"finding #{position} must be an object")
        finding_id = text(raw, "id", f"finding #{position}")
        if finding_id in findings:
            raise CrossCheckError(f"duplicate finding id: {finding_id}")
        findings[finding_id] = _validate_finding(raw, finding_id, sources)
    _check_derivations(findings)
    report["findings"] = list(findings.values())
    return report


def _validate_finding(raw: dict, finding_id: str, sources: dict[str, tuple[Path, str]]) -> dict:
    where = f"finding {finding_id}"
    finding = {
        "id": finding_id,
        "claim": text(raw, "claim", where),
        "mark": choice(raw, "mark", MARKS, where),
        "load_bearing": raw.get("load_bearing"),
    }
    if not isinstance(finding["load_bearing"], bool):
        raise CrossCheckError(f"{where}: `load_bearing` must be true or false")

    if finding["mark"] == "sourced":
        for key in ("source_id", "read_date", "quote"):
            finding[key] = text(raw, key, where)
        _check_date(finding["read_date"], where)
        if finding["source_id"] not in sources:
            raise CrossCheckError(f"{where}: source {finding['source_id']} is not from this task")
        _check_quote(finding["quote"], *sources[finding["source_id"]], where)
    elif finding["mark"] == "derived":
        parents = raw.get("derived_from")
        if (
            not isinstance(parents, list)
            or not parents
            or not all(isinstance(parent, str) for parent in parents)
        ):
            raise CrossCheckError(f"{where}: `derived_from` must be a non-empty list of finding ids")
        finding["derived_from"] = parents
        finding["derivation"] = text(raw, "derivation", where)
    return finding


def _check_date(value: str, where: str) -> None:
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError
        date.fromisoformat(value)
    except ValueError:
        raise CrossCheckError(f"{where}: `read_date` must be a YYYY-MM-DD date") from None


def _check_quote(quote: str, path: Path, sha256: str, where: str) -> None:
    try:
        saved = path.read_bytes()
    except OSError:
        raise CrossCheckError(f"{where}: saved copy {path} is missing or unreadable") from None
    if hashlib.sha256(saved).hexdigest() != sha256:
        raise CrossCheckError(f"{where}: saved copy {path} was modified after it was fetched")
    wanted = normalize(quote)
    if len(wanted) < MIN_QUOTE_CHARS:
        raise CrossCheckError(f"{where}: quote is shorter than {MIN_QUOTE_CHARS} characters")
    if REDACTED in wanted or TRUNCATED in wanted:
        raise CrossCheckError(f"{where}: quote must not contain {REDACTED} or {TRUNCATED}")
    if wanted not in normalize(saved.decode("utf-8")):
        raise CrossCheckError(f"{where}: quote does not appear verbatim in the saved copy")


def _check_derivations(findings: dict[str, dict]) -> None:
    graph = {}
    for finding_id, finding in findings.items():
        graph[finding_id] = parents = finding.get("derived_from", [])
        for parent in parents:
            if parent not in findings:
                raise CrossCheckError(f"finding {finding_id}: derived from unknown finding {parent}")
            if parent == finding_id:
                raise CrossCheckError(f"finding {finding_id}: derived from itself")
    try:
        graphlib.TopologicalSorter(graph).prepare()
    except graphlib.CycleError as exc:
        raise CrossCheckError(f"circular derivation: {' -> '.join(exc.args[1])}") from None


def _inline(value: str) -> str:
    """Flatten to one line and neutralize HTML, links, images and code spans."""
    value = normalize(value).replace("&", "&amp;").replace("<", "&lt;")
    return re.sub(r"([\\`\[\]])", r"\\\1", value)


def _block(text: str) -> list[str]:
    return [f"> {_inline(line)}".rstrip() for line in text.strip().splitlines()]


def render_markdown(
    report: dict, *, report_id: str, task_id: str, author: str, changed: bool,
    created_at: str, source_urls: dict[str, str],
) -> str:
    out = [
        f"# {_inline(report['question'])}",
        "",
        f"- Report: {report_id}",
        f"- Task: {task_id}",
        f"- Author: {_inline(author)}",
        f"- Submitted: {created_at}",
        f"- Changed since last report: {'yes' if changed else 'no'}",
        "",
        "## Answer",
        "",
        *_block(report["answer"]),
        "",
        f"**Confidence:** {report['confidence']}. {_inline(report['confidence_why'])}",
        "",
        "## Findings",
    ]
    for finding in report["findings"]:
        weight = ", load-bearing" if finding["load_bearing"] else ""
        out += [
            "",
            f"### {_inline(finding['id'])} ({finding['mark']}{weight})",
            "",
            _inline(finding["claim"]),
        ]
        if finding["mark"] == "sourced":
            out += [
                "",
                *_block(normalize(finding["quote"])),
                "",
                f"Source: {finding['source_id']}, {_inline(source_urls[finding['source_id']])}"
                f" (read {finding['read_date']})",
            ]
        elif finding["mark"] == "derived":
            parents = ", ".join(_inline(parent) for parent in finding["derived_from"])
            out += ["", f"Derived from {parents}: {_inline(finding['derivation'])}"]
    out += ["", "## Not found", ""]
    out += [f"- {_inline(item)}" for item in report["not_found"]] or ["Nothing listed."]
    out += ["", "## Next task", "", _inline(report["next_task"]), ""]
    return "\n".join(out)
