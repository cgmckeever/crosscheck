"""Epic 1: Report schema validation, tamper check, verbatim quote verification, and Markdown rendering."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from crosscheck.clock import format_timestamp
from crosscheck.db import new_id, reports_dir_for, require_line, require_task
from crosscheck.errors import CrossCheckError

VALID_MARKS = frozenset({"sourced", "derived", "guess"})
VALID_CONFIDENCES = frozenset({"low", "medium", "high"})
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WS_RE = re.compile(r"\s+")


def normalize_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _require_non_empty_str(obj: dict[str, Any], key: str, ctx: str = "report") -> str:
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        raise CrossCheckError(f"{ctx}: '{key}' must be a non-empty string.")
    return val.strip()


def _validate_read_date(value: Any, ctx: str) -> str:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise CrossCheckError(f"{ctx}: 'read_date' must be in YYYY-MM-DD format.")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise CrossCheckError(f"{ctx}: invalid calendar date '{value}': {exc}") from exc
    return value


def _check_acyclic(derived_edges: dict[str, list[str]]) -> None:
    """Detect cycles in derived_from graph using 3-color DFS."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited

    def dfs(node: str) -> None:
        st = state.get(node, 0)
        if st == 1:
            raise CrossCheckError(f"Cyclic 'derived_from' reference involving finding '{node}'.")
        if st == 2:
            return
        state[node] = 1
        for dep in derived_edges.get(node, []):
            dfs(dep)
        state[node] = 2

    for nid in derived_edges:
        if state.get(nid, 0) == 0:
            dfs(nid)


def _render_report_markdown(
    *,
    report_id: str,
    task_id: str,
    line_id: str,
    author: str,
    changed: bool,
    created_at: str,
    payload: dict[str, Any],
) -> str:
    lines: list[str] = [
        f"# Report `{report_id}`",
        "",
        f"- **Task:** `{task_id}`",
        f"- **Line:** `{line_id}`",
        f"- **Author:** `{author}`",
        f"- **Changed:** `{str(changed).lower()}`",
        f"- **Submitted:** `{created_at}`",
        "",
        "## Question",
        "",
        payload["question"],
        "",
        "## Answer",
        "",
        payload["answer"],
        "",
        "## Findings",
        "",
    ]
    for f in payload["findings"]:
        lb = "load-bearing" if f["load_bearing"] else "supporting"
        lines.append(f"### `{f['id']}` ({f['mark']}, {lb})")
        lines.append("")
        lines.append(f"- **Claim:** {f['claim']}")
        if f["mark"] == "sourced":
            lines.append(f"- **Source:** `{f['source_id']}` (read {f['read_date']})")
            lines.append(f"- **Quote:** > {f['quote']}")
        elif f["mark"] == "derived":
            deps = ", ".join(f"`{d}`" for d in f["derived_from"])
            lines.append(f"- **Derived from:** {deps}")
            lines.append(f"- **Derivation:** {f['derivation']}")
        lines.append("")

    lines.extend(
        [
            "## Confidence",
            "",
            f"**{payload['confidence']}** — {payload['confidence_why']}",
            "",
            "## Not Found",
            "",
        ]
    )
    if payload["not_found"]:
        for item in payload["not_found"]:
            lines.append(f"- {item}")
    else:
        lines.append("- *(none)*")

    lines.extend(
        [
            "",
            "## Next Task",
            "",
            payload["next_task"],
            "",
        ]
    )
    return "\n".join(lines)


def submit_report_data(
    conn: sqlite3.Connection,
    *,
    root: Path,
    task_id: str,
    payload: Any,
    now: datetime,
    author: str | None = None,
    changed: bool = True,
) -> dict[str, Any]:
    """Validate and submit a report JSON dict for an open task."""
    task = require_task(conn, task_id)
    if task["status"] != "open":
        raise CrossCheckError(f"Cannot submit report: task '{task_id}' is '{task['status']}'.")
    line = require_line(conn, task["line_id"])
    if line["status"] != "open":
        raise CrossCheckError(
            f"Cannot submit report: line '{line['line_id']}' is '{line['status']}'."
        )

    effective_author_raw = author if author is not None else task["author"]
    if not isinstance(effective_author_raw, str) or not effective_author_raw.strip():
        raise CrossCheckError("Report submission requires a non-empty author (--author or task.author).")
    effective_author = effective_author_raw.strip()

    latest = conn.execute(
        "SELECT report_id, status FROM reports WHERE task_id = ? ORDER BY seq DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if latest is not None and latest["status"] in ("submitted", "approved"):
        raise CrossCheckError(
            f"Task '{task_id}' already has a '{latest['status']}' report ('{latest['report_id']}'). "
            "Resubmission is allowed only after the latest report is returned."
        )

    if not isinstance(payload, dict):
        raise CrossCheckError("Report JSON must be an object.")

    question = _require_non_empty_str(payload, "question")
    answer = _require_non_empty_str(payload, "answer")
    confidence = payload.get("confidence")
    if not isinstance(confidence, str) or confidence not in VALID_CONFIDENCES:
        raise CrossCheckError("'confidence' must be one of: low, medium, high.")
    confidence_why = _require_non_empty_str(payload, "confidence_why")

    not_found = payload.get("not_found")
    if not isinstance(not_found, list) or not all(isinstance(x, str) for x in not_found):
        raise CrossCheckError("'not_found' must be a list of strings.")

    next_task = _require_non_empty_str(payload, "next_task")

    findings_raw = payload.get("findings")
    if not isinstance(findings_raw, list) or len(findings_raw) == 0:
        raise CrossCheckError("'findings' must be a non-empty list.")

    finding_ids: set[str] = set()
    normalized_findings: list[dict[str, Any]] = []
    for idx, f in enumerate(findings_raw):
        ctx = f"findings[{idx}]"
        if not isinstance(f, dict):
            raise CrossCheckError(f"{ctx} must be an object.")
        fid = _require_non_empty_str(f, "id", ctx)
        if fid in finding_ids:
            raise CrossCheckError(f"Duplicate finding id '{fid}'.")
        finding_ids.add(fid)

        claim = _require_non_empty_str(f, "claim", ctx)
        mark = f.get("mark")
        if not isinstance(mark, str) or mark not in VALID_MARKS:
            raise CrossCheckError(f"{ctx}: 'mark' must be one of: sourced, derived, guess.")
        load_bearing = f.get("load_bearing")
        if not isinstance(load_bearing, bool):
            raise CrossCheckError(f"{ctx}: 'load_bearing' must be a boolean.")

        item: dict[str, Any] = {
            "id": fid,
            "claim": claim,
            "mark": mark,
            "load_bearing": load_bearing,
        }
        if mark == "sourced":
            item["source_id"] = _require_non_empty_str(f, "source_id", ctx)
            item["read_date"] = _validate_read_date(f.get("read_date"), ctx)
            quote = f.get("quote")
            if not isinstance(quote, str):
                raise CrossCheckError(f"{ctx}: 'quote' must be a string.")
            item["quote"] = quote
        elif mark == "derived":
            derived_from = f.get("derived_from")
            if (
                not isinstance(derived_from, list)
                or len(derived_from) == 0
                or not all(isinstance(d, str) and d.strip() for d in derived_from)
            ):
                raise CrossCheckError(f"{ctx}: 'derived_from' must be a non-empty list of finding IDs.")
            item["derived_from"] = [d.strip() for d in derived_from]
            item["derivation"] = _require_non_empty_str(f, "derivation", ctx)
        normalized_findings.append(item)

    # Validate sourced quotes & tamper check, plus derived references & acyclicity.
    source_cache: dict[str, str] = {}
    derived_edges: dict[str, list[str]] = {}
    for f in normalized_findings:
        fid = f["id"]
        if f["mark"] == "sourced":
            sid = f["source_id"]
            if sid not in source_cache:
                srow = conn.execute(
                    "SELECT source_id, task_id, file_path, sha256 FROM sources WHERE source_id = ?",
                    (sid,),
                ).fetchone()
                if srow is None:
                    raise CrossCheckError(f"Finding '{fid}': unknown source_id '{sid}'.")
                if srow["task_id"] != task_id:
                    raise CrossCheckError(
                        f"Finding '{fid}': source_id '{sid}' does not belong to task '{task_id}'."
                    )
                src_path = Path(srow["file_path"])
                if not src_path.is_file():
                    raise CrossCheckError(
                        f"Finding '{fid}': saved source file missing at '{src_path}'."
                    )
                raw_disk = src_path.read_bytes()
                actual_sha = hashlib.sha256(raw_disk).hexdigest()
                if actual_sha != srow["sha256"]:
                    raise CrossCheckError(
                        f"Finding '{fid}': source '{sid}' failed sha256 integrity/tamper check."
                    )
                source_cache[sid] = normalize_ws(raw_disk.decode("utf-8", errors="replace"))

            raw_quote = f["quote"]
            norm_quote = normalize_ws(raw_quote)
            if len(norm_quote) < 12:
                raise CrossCheckError(
                    f"Finding '{fid}': normalized quote must be at least 12 characters (got {len(norm_quote)})."
                )
            if "[REDACTED]" in raw_quote or "[REDACTED]" in norm_quote:
                raise CrossCheckError(f"Finding '{fid}': quote must not contain '[REDACTED]'.")
            if "[TRUNCATED]" in raw_quote or "[TRUNCATED]" in norm_quote:
                raise CrossCheckError(f"Finding '{fid}': quote must not contain '[TRUNCATED]'.")
            if norm_quote not in source_cache[sid]:
                raise CrossCheckError(
                    f"Finding '{fid}': quote not found verbatim in saved source '{sid}'."
                )

        elif f["mark"] == "derived":
            for dep in f["derived_from"]:
                if dep == fid:
                    raise CrossCheckError(f"Finding '{fid}': cannot derive from itself.")
                if dep not in finding_ids:
                    raise CrossCheckError(
                        f"Finding '{fid}': derived_from references unknown finding '{dep}'."
                    )
            derived_edges[fid] = list(f["derived_from"])

    _check_acyclic(derived_edges)

    report_id = new_id("rep")
    ts = format_timestamp(now)
    reports_dir = reports_dir_for(root)
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = (reports_dir / f"{report_id}.md").resolve()

    clean_payload = {
        "question": question,
        "answer": answer,
        "findings": normalized_findings,
        "confidence": confidence,
        "confidence_why": confidence_why,
        "not_found": not_found,
        "next_task": next_task,
    }
    markdown = _render_report_markdown(
        report_id=report_id,
        task_id=task_id,
        line_id=task["line_id"],
        author=effective_author,
        changed=changed,
        created_at=ts,
        payload=clean_payload,
    )
    report_path.write_text(markdown, encoding="utf-8")
    try:
        conn.execute(
            """
            INSERT INTO reports (
                report_id, task_id, line_id, author, status, changed,
                report_path, question, answer, findings_json,
                confidence, confidence_why, not_found_json, next_task,
                round_counted, created_at
            ) VALUES (?, ?, ?, ?, 'submitted', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                report_id,
                task_id,
                task["line_id"],
                effective_author,
                1 if changed else 0,
                str(report_path),
                question,
                answer,
                json.dumps(normalized_findings, sort_keys=True),
                confidence,
                confidence_why,
                json.dumps(not_found),
                next_task,
                ts,
            ),
        )
        conn.commit()
    except Exception:
        try:
            report_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        "report_id": report_id,
        "task_id": task_id,
        "author": effective_author,
        "status": "submitted",
        "changed": bool(changed),
        "report_path": str(report_path),
    }


def submit_report_file(
    conn: sqlite3.Connection,
    *,
    root: Path,
    task_id: str,
    report_json_path: str,
    now: datetime,
    author: str | None = None,
    changed: bool = True,
) -> dict[str, Any]:
    path = Path(report_json_path)
    if not path.is_file():
        raise CrossCheckError(f"Report JSON file not found: '{report_json_path}'.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CrossCheckError(f"Failed to parse report JSON '{report_json_path}': {exc}") from exc
    return submit_report_data(
        conn,
        root=root,
        task_id=task_id,
        payload=data,
        now=now,
        author=author,
        changed=changed,
    )
