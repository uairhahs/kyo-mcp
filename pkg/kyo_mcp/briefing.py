"""Bounded briefings for an exact project tag."""

from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.common import is_stale
from kyo_mcp.okf_schema import is_current_status, trust_tier
from kyo_mcp.review import STEERING_TYPES, is_global


def briefing(project: str, budget: int = 4000, include_global: bool = False) -> str:
    """Fit complete entries and an omitted count into a Unicode character budget."""
    if not project.strip() or budget < 32:
        raise ValueError("Supply a project tag and a budget of at least 32 characters.")
    rows = db.query_catalog(include_body=False)
    paths = {r["bundle_path"]: r for r in rows if r.get("bundle_path")}
    entries = {}
    for row in rows:
        tags = row.get("tags") or []
        local = project in tags
        if not local and not (include_global and is_global(row)):
            continue
        node = store.resolve_superseded(row, paths)
        if not is_current_status(node.get("status")):
            continue
        tier = trust_tier(
            node.get("verified"), node.get("generated"), node.get("revision")
        )
        stale = is_stale(node.get("stale_after"))
        key = (
            not local,
            stale,
            node["type"] not in STEERING_TYPES,
            ["Human-Reviewed", "Machine-Confirmed", "Unverified"].index(tier),
            node["id"],
        )
        # Most notes are unverified, so only a review is worth the space.
        label = node["type"] + (f", {tier}" if tier != "Unverified" else "")
        label += ", stale" if stale else ""
        title = node.get("title") or node["id"]
        summary = node.get("description") or ""
        line = " ".join(
            f"{node.get('bundle_path') or node['id']} ({label}) {title} {summary}".split()
        )
        if node["id"] not in entries or key < entries[node["id"]][0]:
            entries[node["id"]] = (key, line)
    selected = []
    omitted = len(entries)
    used = 0
    for _, line in sorted(entries.values()):
        if used + len(line) + 1 + len(f"Omitted: {omitted-1}") <= budget:
            selected.append(line)
            used += len(line) + 1
            omitted -= 1
    return "\n".join([*selected, f"Omitted: {omitted}"])
