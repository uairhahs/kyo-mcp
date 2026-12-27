"""Curation report for the catalogue: what needs a person's attention.

Validation (bundle.validate_bundle) asks whether a bundle follows the
specification. This asks whether the knowledge in it is in good shape:
reachable, fresh, reviewed, sourced, described, and with a way forward
from what is deprecated. Nothing here breaks conformance; every check is
advice.

Each check answers {"total": n, "items": [...]}: `total` counts every
match, and `items` holds at most `limit` of them, so a long list is never
cut short without saying so.
"""

import datetime
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.bundle_format import (
    KYO_CONFLICTS_KEY,
    allows_root_fallback,
    body_link_targets,
    declared_version,
    resolve_link,
    resolve_path_field,
)
from kyo_mcp.common import freshness
from kyo_mcp.okf_schema import (
    STATUSES,
    blank,
    current_verifications,
    is_current_status,
    trust_tier,
)

# Check name -> what it means, in the order the report lists them.
CHECKS = {
    "unreadable": "files that don't parse (a concept's last indexed version is used)",
    "conflicts": "two devices changed the same thing; x-kyo-conflicts has both",
    "broken_links": "links and path fields to concepts that don't exist",
    "superseded_by_unresolved": "superseded_by names no concept in the bundle",
    "malformed_stale_after": "stale_after doesn't parse, so it is never fresh (§5.5)",
    "stale": "past stale_after: someone should check the content again (§5.5)",
    "review_outdated": "every review predates the last change, so it doesn't count (§5.3)",
    "deprecated_without_replacement": "deprecated with no superseded_by (§5.4)",
    "unknown_status": "a status other than draft, stable or deprecated (§5.4)",
    "duplicates": "same title and description as another current concept",
    "similar_titles": "same title as another current concept, punctuation aside",
    "orphans": "no links in or out: reachable only by search",
    "no_description": "no description for indexes, search and previews (§4.1)",
    "no_sources": "no sources: nothing records where the content came from (§5.1)",
    "unverified": "no current review by a person or a process (§5.3)",
    "not_concepts": "markdown files without frontmatter or type, skipped (§3.2)",
}

# What an agent can fix without the user. Reviews are a person's to give.
AGENT_FIXABLE = [
    "conflicts",
    "broken_links",
    "superseded_by_unresolved",
    "stale",
    "deprecated_without_replacement",
    "duplicates",
    "similar_titles",
    "orphans",
    "no_description",
]

# The part of that worth raising at the start of a session: content that may
# mislead whoever reads it. The rest can wait for a curation pass, and would
# make the note permanent in most catalogues: some concepts rightly have no
# links, and some are retired with nothing to replace them.
URGENT = [
    "conflicts",
    "broken_links",
    "superseded_by_unresolved",
    "stale",
    "duplicates",
]


def lint_catalogue(
    limit: int = 20,
    checks: Optional[List[str]] = None,
    now: Optional[datetime.datetime] = None,
    db_path=None,
) -> Dict[str, Any]:
    """Run the curation checks over the catalogue (all, or `checks`)."""
    unknown = set(checks or []) - set(CHECKS)
    if unknown:
        raise ValueError(
            f"Unknown check(s): {', '.join(sorted(unknown))}; "
            f"choose from {', '.join(CHECKS)}"
        )
    report = store.refresh(db_path)
    rows = db.query_catalog(db_path=db_path)
    by_path = {r["bundle_path"]: r for r in rows if r.get("bundle_path")}
    linked: Set[str] = set()
    for link in db.get_all_links(db_path=db_path):
        linked.update((link["source_id"], link["target_id"]))
    fallback = allows_root_fallback(declared_version(store.bundle_dir(db_path)))
    found: Dict[str, List[Dict[str, Any]]] = {name: [] for name in CHECKS}

    def add(name: str, row: Dict[str, Any], detail: str = "") -> None:
        item = {
            "id": row["id"],
            "path": f"{row.get('bundle_path')}.md",
            "title": row.get("title") or "",
        }
        if detail:
            item["detail"] = detail
        found[name].append(item)

    for problem in report["errors"]:
        found["unreadable"].append(
            {"path": problem["path"], "detail": problem["message"]}
        )
    # Refresh doesn't read the root index.md. Unreadable, it declares no
    # okf_version, and exports leave its metadata out (§8.1).
    try:
        (store.bundle_dir(db_path) / "index.md").read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        found["unreadable"].append({"path": "index.md", "detail": str(e)})
    except OSError:
        pass  # it is optional

    found["not_concepts"] = [{"path": p} for p in report["not_concepts"]]

    for row in sorted(rows, key=lambda r: r.get("bundle_path") or r["id"]):
        path = row.get("bundle_path") or ""
        _check_links(row, path, by_path, fallback, add)
        pending = (row.get("metadata") or {}).get(KYO_CONFLICTS_KEY)
        if not blank(pending):
            entries = pending if isinstance(pending, list) else [pending]
            fields = [str(e.get("field")) for e in entries if isinstance(e, dict)]
            add("conflicts", row, ", ".join(dict.fromkeys(fields)))
        state = freshness(row.get("stale_after"), now)
        if state == "malformed":
            add("malformed_stale_after", row, str(row.get("stale_after")))
        elif state == "stale":
            add("stale", row, f"stale after {row.get('stale_after')}")
        verified, generated = row.get("verified"), row.get("generated")
        if current_verifications(verified) and not current_verifications(
            verified, generated, row.get("revision")
        ):
            add(
                "review_outdated",
                row,
                f"last change {(generated or {}).get('at')}",
            )
        status = row.get("status") or "stable"
        if status not in STATUSES:
            add("unknown_status", row, status)
        if status == "deprecated" and blank(row.get("superseded_by")):
            add("deprecated_without_replacement", row)
        if row["id"] not in linked:
            add("orphans", row)
        if blank(row.get("description")):
            add("no_description", row)
        if not [s for s in row.get("sources") or [] if s.get("resource")]:
            add("no_sources", row)
        if trust_tier(verified, generated, row.get("revision")) == "Unverified":
            add("unverified", row)

    copies = _duplicates(rows)
    for row, twin in copies:
        add("duplicates", row, f"same as {twin['id']}")
    for row, twin in _similar_titles(rows, {row["id"] for row, _ in copies}):
        add("similar_titles", row, f"compare with {twin['id']}")

    selected = checks or list(CHECKS)
    out = {
        name: {"total": len(found[name]), "items": found[name][: max(0, limit)]}
        for name in CHECKS
        if name in selected
    }
    return {
        "bundle": report["bundle"],
        "concepts": len(rows),
        "findings": sum(c["total"] for c in out.values()),
        "checks": out,
    }


def _duplicates(
    rows: List[Dict[str, Any]],
) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """(copy, original) for current concepts that share a title and a
    description, ignoring case and spacing. The first by path is the
    original. A shared title alone isn't enough: "Setup" can name many
    things. Which one to keep is for the reader to judge."""
    first: Dict[Tuple[str, str], Dict[str, Any]] = {}
    out = []
    for row in sorted(rows, key=lambda r: r.get("bundle_path") or r["id"]):
        if not is_current_status(row.get("status")) or blank(row.get("description")):
            continue
        title, description = (
            " ".join(str(row.get(field) or "").split()).casefold()
            for field in ("title", "description")
        )
        original = first.setdefault((title, description), row)
        if original is not row:
            out.append((row, original))
    return out


def _similar_titles(
    rows: List[Dict[str, Any]], copies: Set[str]
) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """(later, first) by path for current concepts whose titles have the same
    words, ignoring case, spacing and punctuation. Leaves out `copies`, which
    are reported as duplicates. Two subjects can share a title, so this only
    asks for a look."""
    first: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    out = []
    for row in sorted(rows, key=lambda r: r.get("bundle_path") or r["id"]):
        if not is_current_status(row.get("status")) or row["id"] in copies:
            continue
        words = tuple(re.findall(r"\w+", str(row.get("title") or "").casefold()))
        if words and (original := first.setdefault(words, row)) is not row:
            out.append((row, original))
    return out


def _check_links(
    row: Dict[str, Any],
    path: str,
    by_path: Dict[str, Any],
    fallback: bool,
    add: Callable[..., None],
) -> None:
    """Broken body links and path fields (§6), and superseded_by."""
    if not path:
        return
    seen: Set[str] = set()
    for href in body_link_targets(row.get("body_text") or ""):
        target = resolve_link(href, path)
        if target is not None and target not in by_path and href not in seen:
            seen.add(href)
            add("broken_links", row, href)
    replacement = row.get("superseded_by")
    if isinstance(replacement, str) and replacement.strip():
        target = resolve_path_field(
            replacement.strip(), path, by_path.__contains__, fallback
        )
        if target is None or target not in by_path:
            add("superseded_by_unresolved", row, replacement)
    for link in store.unresolved_path_fields(row, by_path, fallback):
        add("broken_links", row, link)


__all__ = ["AGENT_FIXABLE", "CHECKS", "URGENT", "lint_catalogue"]
