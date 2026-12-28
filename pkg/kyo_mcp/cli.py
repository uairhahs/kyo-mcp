"""
Kyo CLI - Command-line interface for Kyo knowledge graph operations.

Usage:
    kyo-cli <command> [args]

Commands:
    search_concepts <query> [--limit N] [--verified-only] [--type T] [--tag T]
                            [--status S] [--trust-tier T] [--stale-only] [--current-only]
                            [--explain]
    query_catalog <query> [...]                           (alias of search_concepts)
    stats [--tag-limit N]
    get_concept <concept_id>
    create_concept <label> <summary> [--content TEXT | --content-file PATH]
                   [--type TYPE] [--tag T] [--source S] [--status S] [--stale-after D] [--superseded-by ID]
                   [--resource-uri URI] [--link ID[=RELATION]]
    update_concept <concept_id> [--title T] [--summary D]
                   [--content TEXT | --content-file PATH] [--type T]
                   [--tag T | --clear-tags] [--status S] [--resource-uri URI]
                   [--stale-after D] [--superseded-by ID] [--source S | --clear-sources]
    edit <concept_id>
    create_link <source_id> <target_id> <link_type>
    delete_link <source_id> <target_id> [--relation REL]  (alias: unlink_concepts)
    get_links <concept_id> [--direction in|out|both]
    find_path <source_id> <target_id> [--undirected]
    neighborhood <concept_id> [--depth N] [--direction in|out|both] [--limit N]
    trust_status <concept_id>
    verify_concept <concept_id> [--by NAME]
    review [--limit N] [--by NAME] [--list]
    move_concept <concept_id> [--to PATH]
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
    history init | log [--limit N] [--since DATE] [--tag T]
    sync setup [url] --device LABEL | join <url> --device LABEL
    sync now [--allow-mass-removal] [--allow-secrets] | status | stop
    sync refuse --reason TEXT | allow
    sync run [--pull-every MINUTES] [--on-problem COMMAND]
    import_claude_memory [memory_dir ...] [--project NAME] [--projects-dir DIR]
                         [--dry-run] [--update]
    hook session-start [--replace-memory] [--limit N] [--no-global]
                       [--projects-dir DIR]
                       [--no-maintenance]

Every command prints JSON to stdout; failures print a JSON error to stderr
and exit with status 1.
"""

import argparse
import asyncio
import inspect
import json
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

from kyo_mcp import store
from kyo_mcp.bundle_format import DEFAULT_RELATION, replace_once, select_sections
from kyo_mcp.common import GENERATOR, VERSION, freshness, new_node_id, now_iso
from kyo_mcp.database import (
    catalogue_stats,
    close_concepts,
    explain_matches,
    first_matches,
    get_concept_by_id,
    get_links,
    query_catalog,
    resolve_name,
)
from kyo_mcp.graph import build_graph, neighborhood
from kyo_mcp.okf_schema import (
    STATUSES,
    OKFConcept,
    ProvenanceSource,
    current_verifications,
    is_current_status,
    trust_tier,
)
from kyo_mcp.review import review_queue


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
        include_partial=True,
    )
    if args.current_only:
        by_path = {r["bundle_path"]: r for r in query_catalog() if r.get("bundle_path")}
        current = []
        for row in results:
            final = store.resolve_superseded(row, by_path)
            if final is not row:
                old = {"id": row["id"], "title": row["title"]} if args.explain else None
                final = {
                    **final,
                    "partial_match": row["partial_match"],
                    "_score": row["_score"],
                    **({"replaces": old} if old else {}),
                }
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
            if trust_tier(r.get("verified"), r.get("generated"), r.get("revision"))
            != "Unverified"
        ]
    if args.trust_tier:
        results = [
            r
            for r in results
            if trust_tier(r.get("verified"), r.get("generated"), r.get("revision"))
            == args.trust_tier
        ]
    if args.stale_only:
        results = [r for r in results if freshness(r.get("stale_after")) != "fresh"]
    shown = first_matches(results, args.limit if args.limit > 0 else None)
    if args.explain:
        explain_matches(shown, query)
    return shown


def cmd_conflicts(args: argparse.Namespace) -> Any:
    from kyo_mcp.conflicts import resolve

    return resolve(
        args.node_id,
        args.number,
        choice=args.take,
        edit=args.edit,
        revision=args.expected_revision,
    )


def cmd_impact(args: argparse.Namespace) -> Any:
    from kyo_mcp.graph import dependency_impact

    return dependency_impact(args.node_id, args.depth, args.relation, args.limit)


def cmd_briefing(args: argparse.Namespace) -> str:
    from kyo_mcp.briefing import briefing

    return briefing(args.project, args.budget, args.include_global)


def cmd_doctor(args: argparse.Namespace) -> Any:
    from kyo_mcp.doctor import diagnose

    return diagnose()


def cmd_stats(args: argparse.Namespace) -> Any:
    """Catalogue summary: totals, types, statuses, trust tiers, freshness, and tags."""
    return {
        "version": VERSION,
        "bundle": str(store.bundle_dir()),
        **catalogue_stats(tag_limit=args.tag_limit),
    }


def cmd_get_concept(args: argparse.Namespace) -> Any:
    """Get concept by ID."""
    concept = get_concept_by_id(args.concept_id)
    if not concept:
        raise CommandError(f"Concept {args.concept_id} not found")
    concept["revision"] = concept["file_stamp"]["sha256"]
    if args.section:
        concept["body_text"], omitted = select_sections(
            args.concept_id, concept.get("body_text") or "", args.section
        )
        concept["partial"] = True
        concept["omitted_sections"] = omitted
    return concept


def _parse_sources(raw_sources: list[str]) -> list[dict[str, Any]]:
    """Parse repeatable --source values: either a JSON mapping or a bare
    resource string."""
    parsed: list[dict[str, Any]] = []
    for raw in raw_sources:
        text = raw.strip()
        if text.startswith("{"):
            try:
                obj = json.loads(text)
            except json.JSONDecodeError as e:
                raise CommandError(f"Invalid --source JSON: {e}") from e
            if not isinstance(obj, dict):
                raise CommandError("--source JSON must be an object")
        else:
            obj = {"resource": text}
        try:
            source = ProvenanceSource(**obj)
        except Exception as e:
            raise CommandError(f"Invalid --source value: {e}") from e
        parsed.append(source.model_dump(exclude_none=True))
    return parsed


def _replacement_path(node_id: str, replacement_id: str) -> str:
    if replacement_id == node_id:
        raise CommandError("A concept can't supersede itself")
    replacement = get_concept_by_id(replacement_id)
    if not replacement:
        raise CommandError(f"Concept {replacement_id} not found")
    return f"/{replacement['bundle_path']}.md"


def _read_content(source: str) -> str:
    """The body in a file, or on stdin for "-". Kyo gives a concept without
    a body a default one, so empty input is refused: a command that failed
    upstream in a pipe must not wipe a note."""
    name = "stdin" if source == "-" else source
    try:
        data = sys.stdin.buffer.read() if source == "-" else Path(source).read_bytes()
        # Bodies are stored with LF, as they are when read from the bundle.
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
    except OSError as e:
        raise CommandError(f"Can't read {name}: {e.strerror or e}") from e
    except UnicodeDecodeError as e:
        raise CommandError(f"{name} is not UTF-8 text") from e
    if not text.strip():
        raise CommandError(
            f"{name} is empty; nothing was written. For the default body, leave "
            "out --content-file when creating, or update with --content ''"
        )
    return text


def add_content(p: argparse.ArgumentParser, *names: str) -> None:
    group = p.add_mutually_exclusive_group()
    group.add_argument(*names, dest="content", default=None, help="Markdown body")
    group.add_argument(
        "--content-file",
        default=None,
        metavar="PATH",
        help="Read the Markdown body from a file, or from stdin with -",
    )


def _parse_link(value: str) -> tuple[str, str]:
    """--link ID or ID=RELATION. An id can't contain an equals sign."""
    target, separator, relation = value.partition("=")
    if not target or (separator and not relation):
        raise CommandError(f"--link takes ID or ID=RELATION, not {value!r}")
    return target, relation or DEFAULT_RELATION


def cmd_create_concept(args: argparse.Namespace) -> Any:
    """Create a new concept."""
    if args.content_file is not None:
        args.content = _read_content(args.content_file)
    concept_dict: dict[str, Any] = {
        "id": new_node_id(),
        "type": args.type,
        "title": args.label,
        "description": args.summary,
        "status": args.status,
        "generated": {"by": GENERATOR, "at": now_iso()},
    }
    if args.tag:
        concept_dict["tags"] = args.tag
    if args.source:
        concept_dict["sources"] = _parse_sources(args.source)
    if args.stale_after:
        concept_dict["stale_after"] = args.stale_after
    if args.resource_uri:
        concept_dict["resource"] = {"uri": args.resource_uri}
    if args.superseded_by:
        concept_dict["superseded_by"] = _replacement_path("", args.superseded_by)
    body = args.content or f"# {args.label}\n\n{args.summary}\n"
    wanted = [_parse_link(value) for value in args.link]
    with store.locked():
        store.refresh()
        try:
            links = store.link_entries(wanted)
        except KeyError as e:
            raise CommandError(f"{e.args[0]}; nothing was created") from None
        saved = store.save_concept(
            concept_dict, body, create=True, kyo_links=links, _refresh=False
        )
    return {
        "created": True,
        "concept_id": concept_dict["id"],
        "links": len(links),
        "file": str(store.concept_file(saved["bundle_path"])),
        "close": _close_concepts(concept_dict["id"]),
    }


def _close_concepts(concept_id: str) -> list[dict[str, str]]:
    """Existing concepts to link the new one to, or update instead. It is
    already written, so a failure here must not look like one there."""
    try:
        return close_concepts(concept_id)
    except sqlite3.Error as e:
        print(f"kyo: looking for close concepts failed: {e}", file=sys.stderr)
        return []


def cmd_update_concept(args: argparse.Namespace) -> Any:
    """Apply a partial update to an existing concept."""
    if args.content_file is not None:
        # Before taking the lock: stdin may be slow to finish.
        args.content = _read_content(args.content_file)
    with store.locked():
        store.refresh()
        current = get_concept_by_id(args.concept_id)
        if current:
            store.check_revision(current, args.expected_revision)
            return _apply_update(args, current)
        raise CommandError(f"Concept {args.concept_id} not found")


def _apply_update(args: argparse.Namespace, current: dict[str, Any]) -> Any:
    changes: dict[str, Any] = {}
    if args.old_text is not None or args.new_text is not None:
        if (
            args.content is not None
            or not args.old_text
            or args.new_text is None
            or args.old_text == args.new_text
        ):
            raise CommandError(
                "Pass distinct --old-text and --new-text together without --content or --content-file"
            )
        args.content = replace_once(
            args.concept_id,
            current.get("body_text") or "",
            args.old_text,
            args.new_text,
        )
    if args.add_tag or args.remove_tag:
        if (
            args.clear_tags
            or args.tag
            or set(args.add_tag).intersection(args.remove_tag)
        ):
            raise CommandError(
                "Use separate --add-tag and --remove-tag values without --tag or --clear-tags"
            )
        tags = current.get("tags") or []
        updated_tags = [tag for tag in tags if tag not in args.remove_tag]
        for tag in args.add_tag:
            if tag not in updated_tags:
                updated_tags.append(tag)
        if tags != updated_tags:
            changes["tags"] = updated_tags
    if args.title is not None:
        changes["title"] = args.title
    if args.summary is not None:
        changes["description"] = args.summary
    if args.type is not None:
        changes["type"] = args.type
    if args.status is not None:
        changes["status"] = args.status
    if args.clear_tags:
        changes["tags"] = []
    elif args.tag is not None:
        changes["tags"] = args.tag
    if args.resource_uri is not None:
        changes["resource"] = {"uri": args.resource_uri} if args.resource_uri else None
    if args.stale_after is not None:
        changes["stale_after"] = args.stale_after or None
    if args.superseded_by is not None:
        changes["superseded_by"] = (
            _replacement_path(args.concept_id, args.superseded_by)
            if args.superseded_by
            else None
        )
    if args.clear_sources:
        changes["sources"] = []
    elif args.source is not None:
        changes["sources"] = _parse_sources(args.source)
    if not changes and args.content is None and not args.conflicts_settled:
        if args.add_tag or args.remove_tag:
            return {
                "updated": False,
                "concept_id": args.concept_id,
                "title": current.get("title"),
            }
        raise CommandError("Nothing to update: pass at least one field")
    if args.content is not None or {"title", "description", "type"} & set(changes):
        changes["generated"] = {"by": GENERATOR, "at": now_iso()}
    save = store.settle_conflicts if args.conflicts_settled else store.update_concept
    updated = save(
        args.concept_id,
        changes,
        body=args.content,
        expected_revision=current["file_stamp"]["sha256"],
    )
    if updated is None:
        raise CommandError(f"Concept {args.concept_id} not found")
    return {
        "updated": True,
        "concept_id": args.concept_id,
        "title": updated["title"],
    }


def cmd_edit(args: argparse.Namespace) -> Any:
    """Open a concept's file in $VISUAL or $EDITOR, then index the result."""
    from kyo_mcp.editor import edit

    if not sys.stdin.isatty():
        raise CommandError("edit opens your editor, so it needs a terminal")
    return edit(args.concept_id)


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


def cmd_delete_link(args: argparse.Namespace) -> Any:
    """Remove typed link(s) from source to target."""
    removed, in_body = store.remove_link(args.source_id, args.target_id, args.relation)
    if not removed:
        if in_body:
            raise CommandError(
                f"No typed link from {args.source_id} to {args.target_id}; "
                "a body link remains until the body is edited"
            )
        raise CommandError(
            f"No matching link from {args.source_id} to {args.target_id}"
        )
    return {
        "removed": removed,
        "source_id": args.source_id,
        "target_id": args.target_id,
        "in_body": in_body,
    }


def cmd_get_links(args: argparse.Namespace) -> Any:
    """List incoming, outgoing, or all links for a concept."""
    if not get_concept_by_id(args.concept_id):
        raise CommandError(f"Concept {args.concept_id} not found")
    links = get_links(args.concept_id, direction=args.direction)
    titles: dict[str, str] = {}
    enriched = []
    for link in links:
        other = (
            link["target_id"]
            if link["source_id"] == args.concept_id
            else link["source_id"]
        )
        if other not in titles:
            concept = get_concept_by_id(other)
            titles[other] = concept["title"] if concept else ""
        enriched.append(
            {
                **link,
                "direction": "out" if link["source_id"] == args.concept_id else "in",
                "other_id": other,
                "other_title": titles[other],
            }
        )
    return enriched


def cmd_find_path(args: argparse.Namespace) -> Any:
    """Find the shortest chain of links between two concepts."""
    import itertools

    import networkx as nx

    for cid in (args.source_id, args.target_id):
        if not get_concept_by_id(cid):
            raise CommandError(f"Concept {cid} not found")
    graph = build_graph()
    view = graph.to_undirected(as_view=True) if args.undirected else graph
    try:
        path = nx.shortest_path(view, args.source_id, args.target_id)
    except nx.NetworkXNoPath:
        return {"found": False, "path": [], "steps": []}
    steps = []
    for a, b in itertools.pairwise(path):
        forward = graph.get_edge_data(a, b)
        edges = forward or graph.get_edge_data(b, a) or {}
        relation = next(iter(edges.values()), {}).get("type", "?")
        steps.append(
            {
                "from": a,
                "to": b,
                "relation": relation,
                "direction": "forward" if forward else "backward",
            }
        )
    return {
        "found": True,
        "path": [{"id": nid, "title": graph.nodes[nid].get("title")} for nid in path],
        "steps": steps,
    }


def cmd_neighborhood(args: argparse.Namespace) -> Any:
    """The concepts within --depth links of a concept, nearest first."""
    if not get_concept_by_id(args.concept_id):
        raise CommandError(f"Concept {args.concept_id} not found")
    found = neighborhood(build_graph(), args.concept_id, args.depth, args.direction)
    return {"total": len(found), "nodes": found[: args.limit]}


def cmd_trust_status(args: argparse.Namespace) -> Any:
    """Return full trust, freshness, and lifecycle metadata for a concept."""
    r = get_concept_by_id(args.concept_id)
    if not r:
        raise CommandError(f"Concept {args.concept_id} not found")
    generated = r.get("generated") or {}
    verified = r.get("verified") or []
    current = current_verifications(verified, generated, r.get("revision"))
    earlier = [v for v in current_verifications(verified) if v not in current]
    status = r.get("status", "stable")
    return {
        "concept_id": args.concept_id,
        "title": r.get("title"),
        "trust_tier": trust_tier(verified, generated, r.get("revision")),
        "status": status,
        "known_status": status in STATUSES,
        "is_current": is_current_status(status),
        "superseded_by": r.get("superseded_by"),
        "freshness": freshness(r.get("stale_after")),
        "stale_after": r.get("stale_after"),
        "generated": generated,
        "current_verifications": current,
        "earlier_verifications": earlier,
        "sources_count": len(r.get("sources") or []),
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


REVIEW_PREVIEW_LINES = 40


def _say(text: str = "") -> None:
    """Talk to the reviewer on stderr, so stdout stays JSON."""
    print(text, file=sys.stderr, flush=True)


def _ask(question: str) -> str:
    print(question, end="", file=sys.stderr, flush=True)
    try:
        return input().strip().lower()
    except EOFError:
        return "q"


def cmd_review(args: argparse.Namespace) -> Any:
    """Go through the concepts waiting for a human review, best first (see
    review.review_queue), and record a review for each one you confirm.
    With --list, print the queue instead."""
    import getpass

    store.refresh()
    queue = review_queue()
    if args.list:
        return {"total": len(queue), "queue": queue[: args.limit]}
    if not sys.stdin.isatty():
        raise CommandError("review asks questions, so it needs a terminal; use --list")
    actor = (args.by or getpass.getuser()).strip().removeprefix("human:")
    if not actor:
        raise CommandError("Pass --by NAME: the reviewer's name")

    batch = queue[: args.limit]
    reviewed: list[str] = []
    skipped: list[str] = []
    _say(f"{len(queue)} concept(s) wait for a review; going through {len(batch)}.")
    for n, entry in enumerate(batch, 1):
        why = (
            "changed since its last review"
            if entry["reason"] == "changed"
            else "never reviewed"
        )
        with store.locked():
            store.refresh()
            snapshot = get_concept_by_id(entry["id"])
            if not snapshot:
                skipped.append(entry["id"])
                continue
            text = store.read_concept_file(entry["id"]) or ""
        lines = text.splitlines()
        _say(f"\n[{n}/{len(batch)}] {entry['title']}")
        _say(f"{entry['id']} | {entry['type']} | {why} | {entry['inbound']} link(s) in")
        _say(f"{store.concept_file(entry['bundle_path'])}\n")
        _say("\n".join(lines[:REVIEW_PREVIEW_LINES]))
        if len(lines) > REVIEW_PREVIEW_LINES:
            _say(f"... {len(lines) - REVIEW_PREVIEW_LINES} more line(s): f shows them")
        while True:
            answer = _ask(
                "\nReviewed and correct? [y]es, [s]kip, [d]iff, [f]ull text, [q]uit: "
            )
            if answer == "d":
                from kyo_mcp.review import review_diff

                try:
                    _say(review_diff(snapshot))
                except ValueError as exc:
                    _say(f"{exc} Showing the full current note.")
                    _say(text)
                continue
            if answer == "f":
                _say(text)
                continue
            break
        if answer in ("y", "yes"):
            try:
                saved = store.verify_concept(
                    entry["id"],
                    {"by": actor, "at": now_iso()},
                    expected_revision=snapshot["revision"],
                )
            except ValueError as exc:
                _say(str(exc))
                saved = False
            if not saved:
                skipped.append(entry["id"])
                continue
            reviewed.append(entry["id"])
            _say(f"Recorded: reviewed by human:{actor}.")
        elif answer in ("q", "quit"):
            break
        else:
            skipped.append(entry["id"])
    return {
        "reviewed": reviewed,
        "skipped": skipped,
        "by": f"human:{actor}",
        "remaining": len(queue) - len(reviewed),
    }


def cmd_move_concept(args: argparse.Namespace) -> Any:
    """Move a concept's file and rewrite every reference to it."""
    try:
        return store.move_concept(args.concept_id, args.to)
    except KeyError:
        raise CommandError(f"Concept {args.concept_id} not found") from None
    except ValueError as e:
        raise CommandError(str(e)) from e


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
        store.check_delete(args.concept_id)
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
    if not success:
        raise CommandError(bridge.last_error or "Failed to sync to Mnemosyne")
    return {"success": True, "error": None}


async def cmd_sync_to_hindsight(args: argparse.Namespace) -> Any:
    """Queue concept for Hindsight fact extraction."""
    bridge = _bridge()
    success = await bridge.sync_concept_to_hindsight(_load_concept(args.concept_id))
    if not success:
        raise CommandError(bridge.last_error or "Failed to sync to Hindsight")
    return {"success": True, "error": None}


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
    if not success:
        raise CommandError(bridge.last_error or "Failed to trigger consolidation")
    return {"success": True, "error": None}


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
        if args.write:
            store.begin_action("Upgrade the bundle to OKF v0.3")
        report = upgrade_bundle(str(store.bundle_dir()), **kwargs)
        if args.write:
            store.refresh()
        return report


def cmd_history(args: argparse.Namespace) -> Any:
    """Manage local history and recover one concept at a time."""
    if (args.since or args.tag) and args.action != "log":
        raise CommandError("--since and --tag go with history log")
    if args.action in ("show", "restore"):
        from kyo_mcp.recovery import recover

        if not args.node_id or not args.at:
            raise CommandError("Supply a node ID and --at REVISION")
        if args.action == "show" and args.apply is not None:
            raise CommandError("--apply requires history restore")
        return recover(
            args.node_id, args.at, show=args.action == "show", apply=args.apply
        )
    if args.node_id or args.at or args.apply:
        raise CommandError("Use history show or restore with these options")
    from kyo_mcp import history

    with store.locked():
        repo, bundle = store.history_repository(), store.bundle_dir()
        if args.action == "init":
            from kyo_mcp import sync

            result = history.init(repo, bundle)
            next_step = sync.offer()
            return {**result, "next": next_step} if next_step else result
        if args.since or args.tag:
            from kyo_mcp.changes import changes_since

            return changes_since(args.since, args.tag, args.limit)
        return history.log(repo, bundle, limit=args.limit)


def _stop_on_signal() -> threading.Event:
    """An event that SIGINT and SIGTERM set.

    Not from the handler itself: Event.set takes a lock, and the handler
    runs in the main thread, which may hold that lock already, waiting for
    the event or handling another signal. systemd and uvx each send one, so
    two at once are normal. SimpleQueue.put is safe there."""
    import queue
    import signal

    stopped = threading.Event()
    signals: "queue.SimpleQueue[None]" = queue.SimpleQueue()

    def forward() -> None:
        signals.get()
        stopped.set()

    threading.Thread(target=forward, name="kyo-stop", daemon=True).start()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: signals.put(None))
    return stopped


def _sync_run(args: argparse.Namespace) -> Any:
    import logging

    from kyo_mcp import sync

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    stopped = _stop_on_signal()  # it finishes the sync under way
    sync.watch(
        pull_every=max(args.pull_every, 0) * 60,
        on_problem=args.on_problem,
        stopped=stopped,
    )
    return {"stopped": True}


def cmd_sync(args: argparse.Namespace) -> Any:
    """Sync the catalogue between devices through a git remote."""
    from kyo_mcp import sync

    if args.preview or args.apply is not None:
        if args.action not in ("join", "now") or (
            args.preview and args.apply is not None
        ):
            raise CommandError("Use --preview or --apply TOKEN with sync join or now")
        if args.action == "join" and not args.url:
            raise CommandError("sync join needs the remote URL")
        if args.preview:
            return sync.preview(url=args.url if args.action == "join" else None)
    if args.action in ("setup", "join"):
        if not args.device:
            raise CommandError(f"sync {args.action} needs --device LABEL")
        if args.action == "setup":
            return sync.setup(args.url, args.device)
        if not args.url:
            raise CommandError("sync join needs the remote's URL")
        return sync.join(args.url, args.device, expected=args.apply)
    if args.action == "refuse":
        return sync.refuse(args.reason or "")
    if args.action == "allow":
        return sync.allow()
    if args.action == "run":
        return _sync_run(args)
    if args.action == "now":
        return sync.sync_now(
            interactive=not args.background,
            expected=args.apply,
            allow_mass_removal=args.allow_mass_removal,
            allow_secrets=args.allow_secrets,
        )
    return sync.stop() if args.action == "stop" else sync.status()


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
    return import_memory(
        args.memory_dir,
        project=args.project,
        dry_run=args.dry_run,
        update=args.update,
        projects_dir=args.projects_dir,
    )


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
                stdin,
                replace_memory=args.replace_memory,
                limit=args.limit,
                include_global=not args.no_global,
                maintenance=not args.no_maintenance,
                projects_dir=args.projects_dir,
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


def add_projects_dir(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--projects-dir",
        action="append",
        default=None,
        metavar="DIR",
        help="Folder projects live in, for their tags (repeatable; default: "
        "KYO_PROJECTS_DIR, else ~/Projects)",
    )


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
        p.add_argument(
            "--explain",
            action="store_true",
            help="Say which words matched in which fields, and what a result replaces",
        )
        p.set_defaults(func=cmd_search_concepts)

    p = subparsers.add_parser(
        "stats",
        help="Catalogue overview: counts by type, status, trust tier, freshness, and tags",
    )
    p.add_argument("--tag-limit", type=int, default=50, help="Top tags to list")
    p.set_defaults(func=cmd_stats)
    p = subparsers.add_parser("doctor", help="Check local paths and sync state offline")
    p.set_defaults(func=cmd_doctor)
    p = subparsers.add_parser("briefing", help="Summarize an exact project tag")
    p.add_argument("project")
    p.add_argument("--budget", type=int, default=4000, help="Maximum characters")
    p.add_argument("--include-global", action="store_true")
    p.set_defaults(func=cmd_briefing)
    p = subparsers.add_parser("impact", help="Trace incoming dependencies")
    p.add_argument("node_id")
    p.add_argument("--depth", type=int, default=3)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument(
        "--relation", action="append", help="Relation to follow (repeatable)"
    )
    p.set_defaults(func=cmd_impact)
    p = subparsers.add_parser(
        "conflicts", help="List sync conflicts or settle one by number"
    )
    p.add_argument("node_id")
    p.add_argument("number", nargs="?", type=int)
    p.add_argument("--take", choices=["kept", "other"])
    p.add_argument("--edit", help="Replacement text for this field or body passage")
    p.add_argument("--expected-revision", help="Revision from the conflict listing")
    p.set_defaults(func=cmd_conflicts)

    p = subparsers.add_parser("get_concept")
    p.add_argument("concept_id")
    p.add_argument("--section", action="append", help="Read a heading (repeatable)")
    p.set_defaults(func=cmd_get_concept)

    p = subparsers.add_parser("create_concept")
    p.add_argument("label")
    p.add_argument("summary")
    add_content(p, "--content")
    p.add_argument("--type", default="concept")
    p.add_argument("--tag", action="append", default=[], help="Tag (repeatable)")
    p.add_argument(
        "--source",
        action="append",
        default=[],
        help="Source resource or JSON object (repeatable)",
    )
    p.add_argument(
        "--status",
        default="stable",
        choices=list(STATUSES),
        help="Lifecycle status (default: stable)",
    )
    p.add_argument("--stale-after", default=None, help="RFC 3339 timestamp or date")
    p.add_argument(
        "--superseded-by", default=None, help="ID of the replacement concept"
    )
    p.add_argument("--resource-uri", default=None, help="Associated resource URI")
    p.add_argument(
        "--link",
        action="append",
        default=[],
        metavar="ID[=RELATION]",
        help="Link the new concept to this one (repeatable; default relation: "
        f"{DEFAULT_RELATION})",
    )
    p.set_defaults(func=cmd_create_concept)

    p = subparsers.add_parser("update_concept", help="Update fields of a concept")
    p.add_argument("concept_id")
    p.add_argument("--title", default=None)
    p.add_argument("--summary", "--description", dest="summary", default=None)
    p.add_argument("--old-text", help="Unique passage to replace")
    p.add_argument("--new-text", help="Replacement, empty to remove")
    p.add_argument("--add-tag", action="append", default=[])
    p.add_argument("--remove-tag", action="append", default=[])
    p.add_argument("--expected-revision", help="Require this file revision")
    add_content(p, "--content", "--body")
    p.add_argument("--type", default=None)
    p.add_argument("--tag", action="append", default=None, help="Replace tags")
    p.add_argument("--clear-tags", action="store_true", help="Remove all tags")
    p.add_argument("--status", default=None, choices=list(STATUSES))
    p.add_argument("--resource-uri", default=None, help='Set resource URI ("" clears)')
    p.add_argument(
        "--stale-after", default=None, help='Set stale_after date ("" clears)'
    )
    p.add_argument(
        "--superseded-by",
        default=None,
        help='Set replacement concept ID ("" clears)',
    )
    p.add_argument(
        "--source",
        action="append",
        default=None,
        help="Replace sources (resource or JSON object, repeatable)",
    )
    p.add_argument("--clear-sources", action="store_true", help="Remove all sources")
    p.add_argument(
        "--conflicts-settled",
        action="store_true",
        help="Remove the x-kyo-conflicts a sync merge left",
    )
    p.set_defaults(func=cmd_update_concept)

    p = subparsers.add_parser(
        "edit", help="Open a concept's file in $VISUAL or $EDITOR"
    )
    p.add_argument("concept_id")
    p.set_defaults(func=cmd_edit)

    p = subparsers.add_parser("create_link")
    p.add_argument("source_id")
    p.add_argument("target_id")
    p.add_argument("link_type")
    p.set_defaults(func=cmd_create_link)

    for name in ("delete_link", "unlink_concepts"):
        p = subparsers.add_parser(name, help="Remove typed link(s) between concepts")
        p.add_argument("source_id")
        p.add_argument("target_id")
        p.add_argument("--relation", default=None, help="Only remove this relation")
        p.set_defaults(func=cmd_delete_link)

    p = subparsers.add_parser("get_links", help="List a concept's links")
    p.add_argument("concept_id")
    p.add_argument("--direction", choices=["in", "out", "both"], default="both")
    p.set_defaults(func=cmd_get_links)

    p = subparsers.add_parser(
        "find_path", help="Find shortest link path between two concepts"
    )
    p.add_argument("source_id")
    p.add_argument("target_id")
    p.add_argument(
        "--undirected",
        action="store_true",
        help="Follow links in either direction",
    )
    p.set_defaults(func=cmd_find_path)

    p = subparsers.add_parser(
        "neighborhood", help="List the concepts within a few links of a concept"
    )
    p.add_argument("concept_id")
    p.add_argument("--depth", type=int, choices=range(1, 5), default=2)
    p.add_argument("--direction", choices=["in", "out", "both"], default="both")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_neighborhood)

    p = subparsers.add_parser("trust_status", help="Show trust and freshness metadata")
    p.add_argument("concept_id")
    p.set_defaults(func=cmd_trust_status)

    p = subparsers.add_parser(
        "verify_concept", help="Record that you reviewed a concept"
    )
    p.add_argument("concept_id")
    p.add_argument("--by", default=None, help="Reviewer (default: your login)")
    p.set_defaults(func=cmd_verify_concept)

    p = subparsers.add_parser(
        "review", help="Go through the concepts waiting for your review"
    )
    p.add_argument("--limit", type=int, default=10, help="Most concepts to go through")
    p.add_argument("--by", default=None, help="Reviewer (default: your login)")
    p.add_argument(
        "--list", action="store_true", help="Print the queue as JSON, ask nothing"
    )
    p.set_defaults(func=cmd_review)

    p = subparsers.add_parser(
        "move_concept", help="Move a concept's file and rewrite links to it"
    )
    p.add_argument("concept_id")
    p.add_argument(
        "--to",
        default=None,
        help="New path from the bundle root (default: <type>/<title>)",
    )
    p.set_defaults(func=cmd_move_concept)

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
        "history", help="A local git history of the bundle, one commit per write"
    )
    p.add_argument(
        "action",
        choices=["init", "log", "show", "restore"],
        help="init: start it (nothing is recorded until then); log: latest commits",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Commits listed by log, or concepts with --since or --tag",
    )
    p.add_argument(
        "--since",
        metavar="DATE",
        help="log: what changed since then, one entry for each concept",
    )
    p.add_argument(
        "--tag",
        action="append",
        help="log: only concepts with this tag, now or before (repeatable)",
    )
    p.add_argument("node_id", nargs="?")
    p.add_argument("--at", help="Commit to read")
    p.add_argument("--apply", help="Apply a restore preview token")
    p.set_defaults(func=cmd_history)

    p = subparsers.add_parser(
        "sync",
        help="Sync the catalogue between devices through your own git remote",
    )
    p.add_argument(
        "action",
        choices=["setup", "join", "now", "run", "status", "stop", "refuse", "allow"],
        help="setup: put this catalogue in an empty private remote; join: sync "
        "with one already there; now: sync at once; run: keep syncing after every "
        "change, as a service; stop: disconnect this device; "
        "refuse: make setup and join fail here, for a device whose notes another "
        "tool syncs; allow: undo that",
    )
    p.add_argument(
        "url",
        nargs="?",
        help="The remote (setup and join). Setup without one uses the remote "
        "you already added to the history",
    )
    p.add_argument(
        "--pull-every",
        type=float,
        default=5,
        metavar="MINUTES",
        help="run: how often to look for other devices' changes; 0 for never, "
        "when only this device pushes (default: 5)",
    )
    p.add_argument(
        "--on-problem",
        default=None,
        metavar="COMMAND",
        help="run: a program to call with a title and a message when syncing "
        "needs you, once and then daily",
    )
    p.add_argument(
        "--device",
        default=None,
        help="A label for this device, shown in every commit (setup and join)",
    )
    p.add_argument(
        "--allow-mass-removal",
        action="store_true",
        help="Sync even if most concepts disappear, having deleted them on purpose",
    )
    p.add_argument(
        "--allow-secrets",
        action="store_true",
        help="Push even if a note seems to hold a key or token",
    )
    p.add_argument(
        "--reason",
        default=None,
        help="refuse: why, shown to whoever tries to set sync up",
    )
    p.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    p.add_argument(
        "--preview", action="store_true", help="Show changes without applying"
    )
    p.add_argument("--apply", help="Require a matching sync preview token")
    p.set_defaults(func=cmd_sync)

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
    p.add_argument(
        "--update",
        action="store_true",
        help="Update already-imported concepts whose memory file changed",
    )
    add_projects_dir(p)
    p.set_defaults(func=cmd_import_claude_memory)

    p = subparsers.add_parser("hook", help="Claude Code hooks")
    p.add_argument("event", choices=["session-start"])
    p.add_argument(
        "--replace-memory",
        action="store_true",
        help="Tell Claude to keep its memory in Kyo instead of memory files",
    )
    p.add_argument("--limit", type=int, default=12, help="Concepts listed")
    p.add_argument(
        "--no-global",
        action="store_true",
        help="Omit global-tagged and user-type concepts",
    )
    p.add_argument(
        "--no-maintenance",
        action="store_true",
        help="Omit the line on upkeep that is waiting",
    )
    add_projects_dir(p)
    p.set_defaults(func=run_hook)

    p = subparsers.add_parser("trigger_reflection")
    p.add_argument(
        "query", nargs="*", help="Reflection query (words joined with spaces)"
    )
    p.add_argument("--concept-id", default=None, help="Reflect on this concept instead")
    p.set_defaults(func=cmd_trigger_reflection)
    return parser


async def run(argv: list[str] | None = None) -> int:
    """Run a command, then sync in the background if there is reason to."""
    args = build_parser().parse_args(argv)
    if args.func in (cmd_sync, cmd_doctor) or (
        args.func is cmd_history
        and args.action in ("show", "restore")
        and args.apply is None
    ):
        return await _run_command(args)
    from kyo_mcp import sync

    commits: list[None] = []

    def committed() -> None:
        commits.append(None)

    store.on_commit.append(committed)
    try:
        return run_hook(args) if args.func is run_hook else await _run_command(args)
    finally:
        store.on_commit.remove(committed)
        try:
            sync.after_command(wrote=bool(commits))
        except OSError as e:
            print(f"kyo sync: {e}", file=sys.stderr)


async def _run_command(args: argparse.Namespace) -> int:
    try:
        # The bundle is the source of truth: see edits made to it directly.
        # Not for `refresh`, which refreshes and reports itself (a refresh
        # first would leave it reporting a second, no-op pass), nor for
        # `validate_bundle` and `upgrade_bundle`, which read a directory
        # (upgrading the catalogue's own refreshes once it has written),
        # nor for `sync`, which does it itself under its own checks,
        # nor for `move_bundle`, which is how a moved bundle, that refresh
        # refuses, is put right.
        if not (
            args.func is cmd_history and args.action in ("show", "restore")
        ) and args.func not in (
            cmd_refresh,
            cmd_doctor,
            cmd_validate_bundle,
            cmd_upgrade_bundle,
            cmd_move_bundle,
            cmd_sync,
        ):
            store.refresh()
        for argument in ("node_id", "concept_id", "source_id", "target_id"):
            name = getattr(args, argument, None)
            # History recovers notes when the index may be missing or
            # damaged, so an id there doesn't open it.
            if isinstance(name, str) and (args.func is not cmd_history or "/" in name):
                setattr(args, argument, resolve_name(name))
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
