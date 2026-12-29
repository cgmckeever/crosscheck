"""What a finding really rests on: source origins and effective strength."""

import graphlib
import sqlite3
from typing import NamedTuple

STRENGTH = {"guess": 0, "derived": 1, "sourced": 2}


class Basis(NamedTuple):
    strength: int
    source_ids: frozenset[str]


def trace(findings: list[dict]) -> dict[str, Basis]:
    """Resolve every finding of one validated report through its derivations.

    A derived finding is never stronger than `derived`, nor than its weakest
    parent, so anything built on a guess stays a guess.
    """
    by_id = {finding["id"]: finding for finding in findings}
    graph = {finding["id"]: finding.get("derived_from", []) for finding in findings}
    basis: dict[str, Basis] = {}
    for finding_id in graphlib.TopologicalSorter(graph).static_order():
        finding = by_id[finding_id]
        if finding["mark"] == "derived":
            parents = [basis[parent] for parent in finding["derived_from"]]
            basis[finding_id] = Basis(
                min(STRENGTH["derived"], *(parent.strength for parent in parents)),
                frozenset().union(*(parent.source_ids for parent in parents)),
            )
        else:
            sources = [finding["source_id"]] if finding["mark"] == "sourced" else []
            basis[finding_id] = Basis(STRENGTH[finding["mark"]], frozenset(sources))
    return basis


def origin_groups(conn: sqlite3.Connection, line_id: str) -> dict[str, str]:
    """Map each source of the line to a representative of its origin group.

    Sources sharing a final URL or a content hash have one origin, transitively
    (union-find over the source, URL and hash nodes).
    """
    parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(node):
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    rows = conn.execute(
        "SELECT source_id, final_url, sha256 FROM sources JOIN tasks USING (task_id)"
        " WHERE line_id = ?", (line_id,)
    ).fetchall()
    for row in rows:
        for key in ("final_url", "sha256"):
            parent[find((key, row[key]))] = find(("source_id", row["source_id"]))
    return {row["source_id"]: find(("source_id", row["source_id"]))[1] for row in rows}
