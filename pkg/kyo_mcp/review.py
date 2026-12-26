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


def is_global(row: Dict[str, Any]) -> bool:
    """Whether a concept is shown to agents in every project."""
    return row.get("type") == "user" or "global" in (row.get("tags") or [])


def _had_human_review(verified: Any) -> bool:
    entries = verified if isinstance(verified, list) else [verified]
    return any(
        isinstance(e, dict) and str(e.get("by") or "").startswith("human:")
        for e in entries
    )


def review_queue(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Every current concept without a current human review, best first.

    Each entry has the concept's id, title, type, description, bundle_path,
    `inbound` (how many links point at it), `global` (see is_global) and
    `reason`: "changed" when a
    person reviewed it before its content last changed, "unreviewed" when
    no person ever has. Order: changed ones first (they were trusted, and
    the new text hasn't been read), then global ones, then the types that
    steer agents, then the most linked-to, then by id."""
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
                "global": is_global(row),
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
            not e["global"],
            e["type"] not in STEERING_TYPES,
            -e["inbound"],
            e["id"],
        )
    )
    return queue


def review_diff(row: Dict[str, Any]) -> str:
    """Compare exactly the fields covered by the latest human review."""
    import difflib

    import yaml
    from kyo_mcp import database as db
    from kyo_mcp import history, sync
    from kyo_mcp.bundle_format import strip_links_block
    from kyo_mcp.common import parse_instant
    from kyo_mcp.okf_schema import OKFConcept

    reviews = [
        (at, event)
        for event in row.get("verified") or []
        if str(event.get("by")).startswith("human:")
        and (at := parse_instant(event.get("at"))) is not None
    ]
    if not reviews:
        raise ValueError("No previous human review.")
    _, event = max(reversed(reviews), key=lambda pair: pair[0])
    expected = event.get("x-kyo-revision")
    if not expected:
        raise ValueError("The last review has no content fingerprint.")
    repo = sync._Repo(None, interactive=False)
    if not repo.path.is_dir():
        raise ValueError(
            "This device keeps no history, so there is no diff. kyo-cli history "
            "init starts one, for changes made from then on."
        )

    def lines(note: OKFConcept, body: str) -> list[str]:
        header = [
            f"{name}: {getattr(note,name) or ''}"
            for name in ("type", "title", "description")
        ]
        return [*header, "", *body.rstrip("\n").splitlines()]

    # A review may predate a move. Search changed Markdown blobs in batches,
    # independent of path, without checking out or loading entire snapshots.
    try:
        raw = repo.run(
            "log",
            "--format=",
            "--raw",
            "--no-renames",
            "--no-abbrev",
            "-m",
            "-z",
            "HEAD",
            "--",
            "*.md",
        )
        fields = raw.split(b"\0")
        blobs = list(
            dict.fromkeys(
                info.split()[3]
                for info in fields[::2]
                if info.strip().startswith(b":") and info.split()[1].startswith(b"100")
            )
        )
        for start in range(0, len(blobs), 64):
            for data in repo.objects(blobs[start : start + 64]).values():
                if row["id"].encode() not in data:
                    continue
                try:
                    note, body = OKFConcept.from_markdown(data.decode())
                except (ValueError, yaml.YAMLError):
                    continue
                body = strip_links_block(body)
                if note.id != row["id"] or db.content_revision(note, body) != expected:
                    continue
                diff = difflib.unified_diff(
                    lines(note, body),
                    lines(OKFConcept.model_validate(row), row.get("body_text") or ""),
                    fromfile=f"reviewed {event['at']}",
                    tofile="current",
                    lineterm="",
                )
                return "\n".join(diff) or "No changes to the reviewed content."
    except (OSError, history.HistoryError, sync.SyncError) as exc:
        raise ValueError("Local history could not be read.") from exc
    raise ValueError("The reviewed revision is missing from local history.")
