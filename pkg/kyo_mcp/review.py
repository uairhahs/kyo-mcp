"""The review queue: current concepts that no person has reviewed as they
stand now, in the order a reviewer's time is best spent.

A concept counts as human-reviewed only when a `human:` review is newer than
its last content change (OKF §5.3), and only a person can give one: the MCP
tool asks them to confirm, and `kyo-cli review` runs at their terminal. This
module only decides what to show them, and in what order.
"""

from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from kyo_mcp.database import get_all_links, query_catalog
from kyo_mcp.okf_schema import is_current_status, trust_tier

# Types whose content steers how agents act (a preference, a rule, a choice
# already made), so a wrong one does the most harm. Reviewed first.
STEERING_TYPES = ("feedback", "convention", "decision", "user")


def _had_human_review(verified: Any) -> bool:
    entries = verified if isinstance(verified, list) else [verified]
    return any(
        isinstance(e, dict) and str(e.get("by") or "").startswith("human:")
        for e in entries
    )


def review_queue(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Every current concept without a current human review, best first.

    Each entry has the concept's id, title, type, description, bundle_path,
    `inbound` (how many links point at it) and `reason`: "changed" when a
    person reviewed it before its content last changed, "unreviewed" when
    no person ever has. Order: changed ones first (they were trusted, and
    the new text hasn't been read), then the types that steer agents, then
    the most linked-to, then by id."""
    inbound = Counter(link["target_id"] for link in get_all_links(db_path=db_path))
    queue = []
    for row in query_catalog(db_path=db_path, include_body=False):
        if not is_current_status(row.get("status")):
            continue
        if (
            trust_tier(row.get("verified"), row.get("generated"), row.get("revision"))
            == "Human-Reviewed"
        ):
            continue
        queue.append(
            {
                "id": row["id"],
                "title": row.get("title") or "",
                "type": row.get("type"),
                "description": row.get("description") or "",
                "bundle_path": row.get("bundle_path"),
                "inbound": inbound[row["id"]],
                "reason": (
                    "changed"
                    if _had_human_review(row.get("verified"))
                    else "unreviewed"
                ),
            }
        )
    queue.sort(
        key=lambda e: (
            e["reason"] != "changed",
            e["type"] not in STEERING_TYPES,
            -e["inbound"],
            e["id"],
        )
    )
    return queue
