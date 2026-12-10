"""
Kyo CLI - Command-line interface for Kyo knowledge graph operations.

Usage:
    kyo-cli <command> [args]

Commands:
    search_concepts <query> [--limit N] [--verified-only] [--type T] [--tag T]
                            [--status S] [--trust-tier T] [--stale-only] [--current-only]
    query_catalog <query> [...]                           (alias of search_concepts)
    stats [--tag-limit N]
    get_concept <concept_id>
    create_concept <label> <summary> [--content TEXT] [--type TYPE]
    create_link <source_id> <target_id> <link_type>
    verify_concept <concept_id> [--by NAME]
    delete_concept <concept_id> [--local-only]
    sync_to_mnemosyne <concept_id>
    sync_to_hindsight <concept_id>
    check_hindsight_operation <concept_id>
    recall_from_hindsight <query> [--limit N] [--include-retired]
    materialize_from_hindsight <query> [--limit N]
    sync_all [--verify]
    trigger_consolidation
    trigger_reflection [query] [--concept-id ID]
    refresh [--allow-mass-removal]
    lint [--check NAME ...] [--limit N] [--strict]
    export_bundle <out_dir> [--overwrite]
    import_bundle <bundle_dir>
    validate_bundle <bundle_dir> [--strict]
    upgrade_bundle [bundle_dir] [--write] [--title T] [--description D]
    move_bundle <new_dir>
    import_claude_memory [memory_dir ...] [--project NAME] [--dry-run]
    hook session-start [--replace-memory] [--limit N]

Every command prints JSON to stdout; failures print a JSON error to stderr
and exit with status 1.
"""

import argparse
import asyncio
import inspect
import json
import sys
from typing import Any

from kyo_mcp import store
from kyo_mcp.common import GENERATOR, freshness, new_node_id, now_iso
from kyo_mcp.database import catalogue_stats, get_concept_by_id, query_catalog
from kyo_mcp.okf_schema import OKFConcept, is_current_status, trust_tier


def _bridge():
    """Import the bridge (httpx, and Mnemosyne when used) only for commands
    that talk to a memory system, so catalogue-only commands start fast."""
    from kyo_mcp.bridge import BridgeLayer

    return BridgeLayer()


class CommandError(Exception):
    """A user-facing failure, reported as {"error": ...} with exit status 1."""


def _load_concept(concept_id: str) -> OKFConcept:
    concept_data = get_concept_by_id(concept_id)
    if not concept_data:
        raise CommandError(f"Concept {concept_id} not found")
    return OKFConcept.model_validate(concept_data)


def cmd_search_concepts(args: argparse.Namespace) -> Any:
    """Full-text search over concepts with optional structured filters."""
    query = " ".join(args.query)
    results = query_catalog(
        type_filter=args.type,
        search_term=query,
        tags=args.tag,
        status=args.status,
        include_snippets=bool(query.strip()),
    )
    if args.current_only:
        by_path = {r["bundle_path"]: r for r in query_catalog() if r.get("bundle_path")}
        current = []
        for row in results:
            final = store.resolve_superseded(row, by_path)
            if is_current_status(final.get("status")) and all(
                final["id"] != r["id"] for r in current
            ):
                current.append(final)
        results = current
    if args.verified_only:
        # Current reviews only: one older than the last change doesn't
        # count (OKF §5.3).
        results = [
            r
            for r in results
            if trust_tier(r.get("verified"), r.get("generated")) != "Unverified"
        ]
    if args.trust_tier:
        results = [
            r
            for r in results
            if trust_tier(r.get("verified"), r.get("generated")) == args.trust_tier
        ]
    if args.stale_only:
        results = [r for r in results if freshness(r.get("stale_after")) != "fresh"]
    if args.limit and args.limit > 0:
        results = results[: args.limit]
    return results


def cmd_stats(args: argparse.Namespace) -> Any:
    """Catalogue summary: totals, types, statuses, trust tiers, freshness, and tags."""
    return {
        "bundle": str(store.bundle_dir()),
        **catalogue_stats(tag_limit=args.tag_limit),
    }


def cmd_get_concept(args: argparse.Namespace) -> Any:
    """Get concept by ID."""
    concept = get_concept_by_id(args.concept_id)
    if not concept:
        raise CommandError(f"Concept {args.concept_id} not found")
    return concept


def cmd_create_concept(args: argparse.Namespace) -> Any:
    """Create a new concept."""
    concept_dict = {
        "id": new_node_id(),
        "type": args.type,
        "title": args.label,
        "description": args.summary,
        "status": "stable",
        "generated": {"by": GENERATOR, "at": now_iso()},
    }
    if args.tag:
        concept_dict["tags"] = args.tag
    body = args.content or f"# {args.label}\n\n{args.summary}\n"
    saved = store.save_concept(concept_dict, body, create=True)
    return {
        "created": True,
        "concept_id": concept_dict["id"],
        "file": str(store.concept_file(saved["bundle_path"])),
    }


def cmd_create_link(args: argparse.Namespace) -> Any:
    """Create a link between concepts."""
    missing = [i for i in (args.source_id, args.target_id) if not get_concept_by_id(i)]
    if missing:
        raise CommandError(f"Concept(s) not found: {', '.join(missing)}")
    store.add_link(args.source_id, args.target_id, args.link_type)
    return {
        "created": True,
        "source_id": args.source_id,
        "target_id": args.target_id,
        "link_type": args.link_type,
    }


def cmd_verify_concept(args: argparse.Namespace) -> Any:
    """Record a human review of a concept (OKF §5.2), making its trust tier
    Human-Reviewed. The MCP tool asks the human to confirm instead; this is
    the way in for clients that can't, run by a person at a terminal."""
    import getpass

    actor = (args.by or getpass.getuser()).strip().removeprefix("human:")
    if not actor:
        raise CommandError("Pass --by NAME: the reviewer's name")
    if not store.verify_concept(args.concept_id, {"by": actor, "at": now_iso()}):
        raise CommandError(f"Concept {args.concept_id} not found")
    return {"verified": True, "concept_id": args.concept_id, "by": f"human:{actor}"}


async def cmd_delete_concept(args: argparse.Namespace) -> Any:
    """Delete a concept, its links, and what it synced to the memory
    systems (unless --local-only). A failed remote delete keeps the concept
    so it can be retried. Also takes the id of a concept already gone from
    the catalogue (its file deleted, moved, or replaced) whose memories are
    still pending deletion."""
    from kyo_mcp.database import clear_pending_deletion, get_pending_deletion

    node = get_concept_by_id(args.concept_id)
    if node is None and get_pending_deletion(args.concept_id) is None:
        raise CommandError(f"Concept {args.concept_id} not found")
    result: dict[str, Any] = {"deleted": True, "concept_id": args.concept_id}
    if not args.local_only:
        bridge = _bridge()
        remote = await bridge.delete_concept_from_memory_systems(args.concept_id)
        if bridge.last_error:
            raise CommandError(
                f"{bridge.last_error}; concept kept (retry, or use --local-only)"
            )
        result.update(remote)
    clear_pending_deletion(args.concept_id)
    if node is not None:
        store.delete_concept(args.concept_id, tombstone=False)
    return result


async def cmd_sync_to_mnemosyne(args: argparse.Namespace) -> Any:
    """Sync concept to Mnemosyne."""
    bridge = _bridge()
    success = await bridge.sync_concept_to_mnemosyne(_load_concept(args.concept_id))
    return {"success": success, "error": bridge.last_error}


async def cmd_sync_to_hindsight(args: argparse.Namespace) -> Any:
    """Queue concept for Hindsight fact extraction."""
    bridge = _bridge()
    success = await bridge.sync_concept_to_hindsight(_load_concept(args.concept_id))
    return {"success": success, "error": bridge.last_error}


async def cmd_check_hindsight_operation(args: argparse.Namespace) -> Any:
    """Check the status of a concept's in-flight Hindsight sync operation."""
    return await _bridge().check_hindsight_operation(args.concept_id)


async def cmd_recall_from_hindsight(args: argparse.Namespace) -> Any:
    """Recall from Hindsight."""
    bridge = _bridge()
    results = await bridge.recall_from_hindsight(
        " ".join(args.query),
        top_k=args.limit or 10,
        current_only=not args.include_retired,
    )
    if bridge.last_error:
        raise CommandError(bridge.last_error)
    return results


async def cmd_materialize_from_hindsight(args: argparse.Namespace) -> Any:
    """Pull memories back from Hindsight into the local catalogue."""
    bridge = _bridge()
    stats = await bridge.materialize_from_hindsight(
        " ".join(args.query), top_k=args.limit or 10
    )
    if bridge.last_error:
        raise CommandError(bridge.last_error)
    return stats


async def cmd_sync_all(args: argparse.Namespace) -> Any:
    """Sync all concepts; --verify first checks every synced node's Hindsight
    document and resubmits any that is missing or holds another version, and
    reports the bank's documents that no node owns (hindsight_orphan_ids)."""
    bridge = _bridge()
    stats = await bridge.sync_all_concepts(verify=args.verify)
    # Exit status stays 0 so callers keep the counts of a partial sync;
    # last_error (null when all went well) says something failed.
    return {**stats, "last_error": bridge.last_error}


async def cmd_trigger_consolidation(args: argparse.Namespace) -> Any:
    """Trigger Hindsight consolidation."""
    bridge = _bridge()
    success = await bridge.trigger_consolidation()
    return {"success": success, "error": bridge.last_error}


async def cmd_trigger_reflection(args: argparse.Namespace) -> Any:
    """Ask Hindsight to reflect on a free-text query, or on a concept (its
    title and description become the query)."""
    query = " ".join(args.query)
    if args.concept_id:
        concept = _load_concept(args.concept_id)
        query = f"{concept.title}: {concept.description or ''}".strip()
    if not query:
        raise CommandError("Pass a query or --concept-id")
    bridge = _bridge()
    result = await bridge.trigger_reflection(query)
    if bridge.last_error:
        raise CommandError(bridge.last_error)
    return {"query": query, "result": result}


def cmd_refresh(args: argparse.Namespace) -> Any:
    """Re-read the bundle and report what changed."""
    return store.refresh(allow_mass_removal=args.allow_mass_removal)


def cmd_lint(args: argparse.Namespace) -> Any:
    """The curation report (kyo_mcp/lint.py). With --strict, exit 1 if any
    selected check has findings."""
    from kyo_mcp.lint import lint_catalogue

    report = lint_catalogue(limit=args.limit, checks=args.check)
    if args.strict and report["findings"]:
        raise CommandError(
            f"{report['findings']} finding(s): " + json.dumps(report["checks"])
        )
    return report


def cmd_upgrade_bundle(args: argparse.Namespace) -> Any:
    """Upgrade a bundle (default: the catalogue's own) from OKF v0.2 to
    v0.3. A dry run unless --write."""
    from kyo_mcp.upgrade import upgrade_bundle

    kwargs = {"write": args.write, "title": args.title, "description": args.description}
    if args.bundle_dir:
        return upgrade_bundle(args.bundle_dir, **kwargs)
    with store.locked():
        report = upgrade_bundle(str(store.bundle_dir()), **kwargs)
        if args.write:
            store.refresh()
        return report


def cmd_move_bundle(args: argparse.Namespace) -> Any:
    """Move the catalogue's bundle to a new folder, or adopt one already
    moved there, keeping the index and its sync state."""
    return store.move_bundle(args.new_dir)


def cmd_import_claude_memory(args: argparse.Namespace) -> Any:
    """Import Claude Code memory folders (default: every project's under
    ~/.claude/projects) as concepts."""
    from kyo_mcp.claude_code import import_memory

    if args.project and len(args.memory_dir) != 1:
        raise CommandError("--project needs exactly one memory_dir")
    return import_memory(args.memory_dir, project=args.project, dry_run=args.dry_run)


def run_hook(args: argparse.Namespace) -> int:
    """A Claude Code hook. It reads the hook's JSON on stdin and prints
    JSON for Claude Code. It never fails the session: on any error it
    prints nothing, and the reason goes to stderr, with exit status 0."""
    from kyo_mcp.claude_code import session_start_hook

    try:
        store.refresh()
        stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
        print(
            session_start_hook(
                stdin, replace_memory=args.replace_memory, limit=args.limit
            )
        )
    except Exception as e:
        print(f"kyo hook: {e}", file=sys.stderr)
    return 0


def cmd_export_bundle(args: argparse.Namespace) -> Any:
    """Export the catalogue as an OKF v0.3 bundle."""
    from kyo_mcp.bundle import export_bundle

    return export_bundle(args.out_dir, overwrite=args.overwrite)


def cmd_import_bundle(args: argparse.Namespace) -> Any:
    """Import an OKF bundle into the catalogue."""
    from kyo_mcp.bundle import import_bundle

    return import_bundle(args.bundle_dir)


def cmd_validate_bundle(args: argparse.Namespace) -> Any:
    """Check a bundle against OKF v0.3 with the specification's validator.
    Exits 1 on a conformance error, or with --strict on a warning too."""
    from kyo_mcp.bundle import validate_bundle

    result = validate_bundle(args.bundle_dir)
    failures = result["errors"] + (result["warnings"] if args.strict else [])
    if failures:
        kind = "finding(s)" if args.strict else "conformance error(s)"
        raise CommandError(f"{len(failures)} {kind}: " + json.dumps(failures))
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Kyo CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    for name in ("search_concepts", "query_catalog"):
        p = subparsers.add_parser(name)
        p.add_argument(
            "query", nargs="*", help="Search query (words joined with spaces)"
        )
        p.add_argument("--limit", type=int, default=10)
        p.add_argument("--verified-only", action="store_true")
        p.add_argument("--type", default=None, help="Only concepts of this type")
        p.add_argument(
            "--tag", action="append", default=None, help="Require tag (repeatable)"
        )
        p.add_argument("--status", default=None, help="Only concepts with this status")
        p.add_argument(
            "--trust-tier",
            default=None,
            choices=["Unverified", "Machine-Confirmed", "Human-Reviewed"],
            help="Only concepts with this trust tier",
        )
        p.add_argument(
            "--stale-only",
            action="store_true",
            help="Only concepts past stale_after or with a malformed stale_after",
        )
        p.add_argument(
            "--current-only",
            action="store_true",
            help="Current knowledge only, following superseded_by",
        )
        p.set_defaults(func=cmd_search_concepts)

    p = subparsers.add_parser(
        "stats",
        help="Catalogue overview: counts by type, status, trust tier, freshness, and tags",
    )
    p.add_argument("--tag-limit", type=int, default=50, help="Top tags to list")
    p.set_defaults(func=cmd_stats)

    p = subparsers.add_parser("get_concept")
    p.add_argument("concept_id")
    p.set_defaults(func=cmd_get_concept)

    p = subparsers.add_parser("create_concept")
    p.add_argument("label")
    p.add_argument("summary")
    p.add_argument("--content", default=None, help="Markdown body")
    p.add_argument("--type", default="concept")
    p.add_argument("--tag", action="append", default=[], help="Tag (repeatable)")
    p.set_defaults(func=cmd_create_concept)

    p = subparsers.add_parser("create_link")
    p.add_argument("source_id")
    p.add_argument("target_id")
    p.add_argument("link_type")
    p.set_defaults(func=cmd_create_link)

    p = subparsers.add_parser(
        "verify_concept", help="Record that you reviewed a concept"
    )
    p.add_argument("concept_id")
    p.add_argument("--by", default=None, help="Reviewer (default: your login)")
    p.set_defaults(func=cmd_verify_concept)

    p = subparsers.add_parser("delete_concept")
    p.add_argument("concept_id")
    p.add_argument(
        "--local-only",
        action="store_true",
        help="Delete locally only, leaving synced memories in place",
    )
    p.set_defaults(func=cmd_delete_concept)

    for name, func in (
        ("sync_to_mnemosyne", cmd_sync_to_mnemosyne),
        ("sync_to_hindsight", cmd_sync_to_hindsight),
        ("check_hindsight_operation", cmd_check_hindsight_operation),
    ):
        p = subparsers.add_parser(name)
        p.add_argument("concept_id")
        p.set_defaults(func=func)

    p = subparsers.add_parser("recall_from_hindsight")
    p.add_argument("query", nargs="*", help="Search query (words joined with spaces)")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument(
        "--include-retired",
        action="store_true",
        help="Also recall memories of deprecated and unknown-status nodes",
    )
    p.set_defaults(func=cmd_recall_from_hindsight)

    p = subparsers.add_parser("materialize_from_hindsight")
    p.add_argument("query", nargs="*", help="Search query (words joined with spaces)")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=cmd_materialize_from_hindsight)

    p = subparsers.add_parser("sync_all")
    p.add_argument(
        "--verify",
        action="store_true",
        help=(
            "check each synced node's Hindsight document first (one request "
            "per node), and report documents no node owns"
        ),
    )
    p.set_defaults(func=cmd_sync_all)
    subparsers.add_parser("trigger_consolidation").set_defaults(
        func=cmd_trigger_consolidation
    )

    p = subparsers.add_parser(
        "refresh", help="Re-read the bundle (the store) and report changes"
    )
    p.add_argument(
        "--allow-mass-removal",
        action="store_true",
        help="Remove the nodes of files deleted on purpose even when that is "
        "most of the catalogue (refused otherwise, as an unmounted bundle)",
    )
    p.set_defaults(func=cmd_refresh)

    p = subparsers.add_parser("export_bundle", help="Export as an OKF v0.3 bundle")
    p.add_argument("out_dir")
    p.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace a previous Kyo export in out_dir",
    )
    p.set_defaults(func=cmd_export_bundle)

    p = subparsers.add_parser("import_bundle", help="Import an OKF bundle")
    p.add_argument("bundle_dir")
    p.set_defaults(func=cmd_import_bundle)

    p = subparsers.add_parser(
        "validate_bundle",
        help="Check a bundle against OKF v0.3; exit 1 on a conformance error",
    )
    p.add_argument("bundle_dir")
    p.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    p.set_defaults(func=cmd_validate_bundle)

    p = subparsers.add_parser(
        "lint", help="Curation report: what in the catalogue needs attention"
    )
    p.add_argument(
        "--check",
        action="append",
        default=None,
        help="Run only this check (repeatable); see kyo_mcp/lint.py CHECKS",
    )
    p.add_argument("--limit", type=int, default=20, help="Items listed per check")
    p.add_argument("--strict", action="store_true", help="exit 1 on any finding")
    p.set_defaults(func=cmd_lint)

    p = subparsers.add_parser(
        "upgrade_bundle",
        help="Upgrade a bundle from OKF v0.2 to v0.3 (a dry run unless --write)",
    )
    p.add_argument(
        "bundle_dir", nargs="?", default=None, help="Default: the catalogue's bundle"
    )
    p.add_argument("--write", action="store_true", help="Change the files")
    p.add_argument("--title", default=None, help="Bundle title, if it has none")
    p.add_argument(
        "--description", default=None, help="Bundle description, if it has none"
    )
    p.set_defaults(func=cmd_upgrade_bundle)

    p = subparsers.add_parser(
        "move_bundle",
        help="Move the bundle to a new folder, or adopt one you already moved",
    )
    p.add_argument("new_dir", help="Where the bundle goes (or now is)")
    p.set_defaults(func=cmd_move_bundle)

    p = subparsers.add_parser(
        "import_claude_memory",
        help="Import Claude Code memory files as concepts (they are only read)",
    )
    p.add_argument(
        "memory_dir",
        nargs="*",
        help="A project's memory folder (default: all under ~/.claude/projects)",
    )
    p.add_argument("--project", default=None, help="Project name to tag them with")
    p.add_argument(
        "--dry-run", action="store_true", help="Report what would be imported"
    )
    p.set_defaults(func=cmd_import_claude_memory)

    p = subparsers.add_parser("hook", help="Claude Code hooks")
    p.add_argument("event", choices=["session-start"])
    p.add_argument(
        "--replace-memory",
        action="store_true",
        help="Tell Claude to keep its memory in Kyo instead of memory files",
    )
    p.add_argument("--limit", type=int, default=12, help="Concepts listed")
    p.set_defaults(func=run_hook)

    p = subparsers.add_parser("trigger_reflection")
    p.add_argument(
        "query", nargs="*", help="Reflection query (words joined with spaces)"
    )
    p.add_argument("--concept-id", default=None, help="Reflect on this concept instead")
    p.set_defaults(func=cmd_trigger_reflection)
    return parser


async def run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.func is run_hook:
        return run_hook(args)
    try:
        # The bundle is the source of truth: see edits made to it directly.
        # Not for `refresh`, which refreshes and reports itself (a refresh
        # first would leave it reporting a second, no-op pass), nor for
        # `validate_bundle` and `upgrade_bundle`, which read a directory
        # (upgrading the catalogue's own refreshes once it has written),
        # nor for `move_bundle`, which is how a moved bundle, that refresh
        # refuses, is put right.
        if args.func not in (
            cmd_refresh,
            cmd_validate_bundle,
            cmd_upgrade_bundle,
            cmd_move_bundle,
        ):
            store.refresh()
        result = args.func(args)
        if inspect.isawaitable(result):
            result = await result
    except Exception as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        return 1
    print(json.dumps(result, default=str))
    return 0


def main() -> None:
    sys.exit(asyncio.run(run()))


if __name__ == "__main__":
    main()
