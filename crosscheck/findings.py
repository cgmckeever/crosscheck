"""Pure logic over a report's findings: derivation graph, strength, source leaves."""

from .validate import Refusal

STRENGTH = {"guess": 0, "derived": 1, "sourced": 2}


def derivation_order(findings):
    """Findings ordered so everything comes after what it is derived from."""
    pending = {f["id"]: set(f.get("derived_from", ())) for f in findings}
    by_id = {f["id"]: f for f in findings}
    order = []
    while pending:
        ready = [i for i, needs in pending.items() if not needs]
        if not ready:
            raise Refusal(f"derived_from forms a cycle among: {', '.join(sorted(pending))}")
        for i in ready:
            order.append(by_id[i])
            del pending[i]
        for needs in pending.values():
            needs.difference_update(ready)
    return order


def effective_strengths(findings):
    """A derived finding is never stronger than its weakest input."""
    strength = {}
    for f in derivation_order(findings):
        if f["mark"] == "derived":
            strength[f["id"]] = min(1, *(strength[d] for d in f["derived_from"]))
        else:
            strength[f["id"]] = STRENGTH[f["mark"]]
    return strength


def source_leaves(findings):
    """Map each finding ID to every source_id it ultimately rests on."""
    leaves = {}
    for f in derivation_order(findings):
        if f["mark"] == "sourced":
            leaves[f["id"]] = {f["source_id"]}
        else:
            leaves[f["id"]] = set().union(*(leaves[d] for d in f.get("derived_from", ())))
    return leaves


def origin_groups(sources):
    """Union-find: sources sharing a final_url OR a sha256 are one origin.

    Returns {source_id: group key}.
    """
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for s in sources:
        parent[find(("url", s["final_url"]))] = find(("sha", s["sha256"]))
    return {s["source_id"]: find(("url", s["final_url"])) for s in sources}
