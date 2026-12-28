"""
Kyo MCP Server: Core Logic & Tool Implementation.
A knowledge graph stored as an Open Knowledge Format (OKF) v0.3 bundle:
concepts with `generated`, `verified` and `sources` (docs/SPEC.md §5), typed
links, and trust tiers computed from current reviews only (§5.3).

MCP 2026-07-28 spec: stateless protocol, MRTR, Streamable HTTP transport.

The bundle of OKF concept files is the source of truth (kyo_mcp/store.py);
SQLite is an index derived from it. Every tool first refreshes the index
from the files, so edits made to them directly are always seen, and every
write goes through the store, which writes the file before indexing it.
Several server processes (one per stdio client, plus the CLI) can share one
store, so no graph state is cached in memory; graph algorithms build a
NetworkX view on demand.
"""

import asyncio
import functools
import inspect
import ipaddress
import itertools
import logging
import sqlite3
from contextvars import ContextVar
from typing import Annotated, Any, Dict, List, Literal, Optional

import networkx as nx
from kyo_mcp import store, sync
from kyo_mcp.bridge import BridgeLayer, hindsight_configured, mnemosyne_available
from kyo_mcp.bundle import BundleError, export_bundle, import_bundle, validate_bundle
from kyo_mcp.bundle_format import (
    DEFAULT_RELATION,
    KYO_CONFLICTS_KEY,
    allows_root_fallback,
    declared_version,
    one_line,
    replace_once,
    select_sections,
    suggested_path,
)
from kyo_mcp.common import GENERATOR, VERSION, freshness, new_node_id, now_iso
from kyo_mcp.database import catalogue_stats as get_catalogue_stats
from kyo_mcp.database import (
    clear_pending_deletion,
    close_concepts,
    explain_matches,
    first_matches,
    get_concept_by_id,
    get_links,
    get_pending_deletion,
    query_catalog,
    resolve_name,
)
from kyo_mcp.graph import build_graph, neighborhood
from kyo_mcp.lint import AGENT_FIXABLE, CHECKS
from kyo_mcp.lint import lint_catalogue as lint_catalogue_report
from kyo_mcp.okf_schema import (
    STATUSES,
    ConceptStatus,
    GeneratedInfo,
    OKFConcept,
    ProvenanceSource,
    TrustTier,
    current_verifications,
    is_current_status,
)
from kyo_mcp.okf_schema import trust_tier as compute_trust_tier
from kyo_mcp.ontology import OntologyAnnotation, export_to_rdf_turtle
from kyo_mcp.review import review_queue as review_queue_rows
from mcp.server.elicitation import (
    AcceptedElicitation,
    CancelledElicitation,
    DeclinedElicitation,
)
from mcp.server.mcpserver import Context, Elicit, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

# Clients pass this to the model with the tools, so it reaches agents that
# have neither the skill nor the SessionStart hook. Keep it short: it is in
# the context of every session.
INSTRUCTIONS = (
    "Kyo is the user's long-term knowledge catalogue, shared by every agent "
    "and device they use. Search it (search_knowledge, small limit) before "
    "work on a project, host or recurring problem. Record what a later "
    "session would need and couldn't cheaply rediscover, updating an existing "
    "concept before creating a new one.\n\n"
    "Keep it true as you work. Treat a concept as a lead, not proof. When one "
    "turns out to be wrong or out of date, check the facts, then correct it "
    "(update_kyo_node) or retire it (status deprecated, with superseded_by) in "
    "the same session. When you create a concept, link it to those it relates "
    "to. Ask the user before deleting one, and never record a review "
    "yourself. To tidy the whole catalogue when the user asks, start from "
    "lint_catalogue."
)

mcp = MCPServer(
    name="Kyo Catalogue Manager",
    title="Kyo Knowledge Catalogue",
    description="OKF v0.3 knowledge graph kept as plain markdown files, with optional Hindsight and Mnemosyne sync",
    version=VERSION,
    instructions=INSTRUCTIONS,
)


def _annotations(
    title: str,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
    open_world: bool = False,
) -> ToolAnnotations:
    """MCP tool hints, so a client can tell a lookup from a change without
    going by the tool's name. open_world marks tools that reach Hindsight
    or Mnemosyne rather than only the local catalogue."""
    return ToolAnnotations(
        title=title,
        read_only_hint=read_only,
        destructive_hint=destructive and not read_only,
        idempotent_hint=idempotent or read_only,
        open_world_hint=open_world,
    )


def _name(node_id: str) -> str:
    """What to call a node in an answer: its path, which says what it is
    about. Agents pass on what they are given, and people see it in the tool
    calls, where a bare id tells them nothing. The id if it has no path."""
    node = get_concept_by_id(node_id)
    return (node or {}).get("bundle_path") or node_id


_NODE_ARGUMENTS = ("node_id", "source_id", "target_id")


def _takes_paths(fn):
    """Let a tool's node arguments be paths. They become ids before the tool
    runs, so a file moved meanwhile can't change which node it acts on."""
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    async def resolved(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        given = {n: bound.arguments[n] for n in _NODE_ARGUMENTS if n in bound.arguments}
        if not all(get_concept_by_id(name) for name in given.values()):
            await _blocking(store.refresh)
            for argument, name in given.items():
                bound.arguments[argument] = resolve_name(name)
        return await fn(*bound.args, **bound.kwargs)

    return resolved


def kyo_tool(title: str, **hints: bool):
    """Register an MCP tool that first refreshes the index from the bundle,
    so every tool sees the files as they are now. `title` and the hints
    become the tool's annotations (see _annotations)."""

    def register(fn):
        fn = _takes_paths(fn)

        @functools.wraps(fn)
        async def refreshed(*args, **kwargs):
            await _blocking(store.refresh)
            return await fn(*args, **kwargs)

        return mcp.tool(title=title, annotations=_annotations(title, **hints))(
            refreshed
        )

    return register


async def _blocking(fn, *args, **kwargs):
    """Run store or bundle work in a worker thread. It reads and writes
    files and waits for the store's cross-process lock, which can take a
    while when another process holds it; on the event loop that would
    stall every other client of an HTTP server."""
    return await asyncio.to_thread(fn, *args, **kwargs)


def _require_node(node_id: str) -> Dict[str, Any]:
    node = get_concept_by_id(node_id)
    if not node:
        raise ToolError(f"Node {node_id} not found in catalogue.")
    return node


def _replacement_path(node_id: str, replacement_id: str) -> str:
    """The `superseded_by` value (§5.4) naming another node: its file's
    path from the bundle root."""
    if replacement_id == node_id:
        raise ToolError("A node can't supersede itself.")
    replacement = _require_node(resolve_name(replacement_id))
    return f"/{replacement['bundle_path']}.md"


def _tier(row: Dict[str, Any]) -> str:
    return compute_trust_tier(
        row.get("verified"), row.get("generated"), row.get("revision")
    )


def _superseded(
    row: Dict[str, Any],
    rows_by_path: Dict[str, Any],
    root_fallback: Optional[bool] = None,
) -> Dict[str, Any]:
    """Follow `superseded_by` (§5.4) from a deprecated node to the node that
    replaces it, through a chain of them; the node itself if there's none."""
    return store.resolve_superseded(row, rows_by_path, root_fallback=root_fallback)


def _preview_description(text: Optional[str], max_chars: int = 240) -> str:
    summary = one_line(text)
    if len(summary) <= max_chars:
        return summary
    return summary[: max_chars - 3].rstrip() + "..."


def _useful_snippet(row: Dict[str, Any]) -> Optional[str]:
    """Return the body match snippet when it adds context beyond the title
    and description already shown in search results."""
    snippet = row.get("match_snippet")
    if not snippet:
        return None
    plain = snippet.replace("**", "").strip().lower()
    if not plain:
        return None
    title = one_line(row.get("title")).lower()
    description = one_line(row.get("description")).lower()
    default_body = one_line(f"# {title} {description}").lower()
    if plain in title or plain in description or plain in default_body:
        return None
    return snippet


# Headings named per search result; the rest are in the node itself.
_MAX_SECTIONS_SHOWN = 4


def _is_current(row: Dict[str, Any]) -> bool:
    """Current knowledge (§5.4): not deprecated, and a known status."""
    return is_current_status(row.get("status"))


def _parse_sources(sources: List[Dict[str, Any]]) -> List[ProvenanceSource]:
    parsed: List[ProvenanceSource] = []
    for entry in sources:
        if not isinstance(entry, dict):
            raise ToolError("Each source must be a mapping with at least 'resource'.")
        try:
            parsed.append(ProvenanceSource(**entry))
        except ValidationError as e:
            raise ToolError(f"Invalid source entry: {e}") from e
    return parsed


def _parse_ontology(ontology: Dict[str, Any]) -> Optional[OntologyAnnotation]:
    if not ontology:
        return None
    try:
        return OntologyAnnotation.model_validate(ontology)
    except ValidationError as e:
        raise ToolError(f"Invalid ontology annotation: {e}") from e


class NewLink(BaseModel):
    """A link from the node being created."""

    model_config = ConfigDict(extra="forbid")

    target_id: str
    relation_type: str = DEFAULT_RELATION


@mcp.tool(title="Create a node", annotations=_annotations("Create a node"))
async def create_kyo_node(
    title: str,
    description: str,
    resource_uri: Optional[str] = None,
    concept_type: str = "concept",
    tags: Optional[list[str]] = None,
    status: ConceptStatus = "stable",
    stale_after: Optional[str] = None,
    sources: Optional[List[Dict[str, Any]]] = None,
    body: Optional[str] = None,
    superseded_by: Optional[str] = None,
    ontology: Optional[Dict[str, Any]] = None,
    links: Optional[List[NewLink]] = None,
) -> str:
    """Create a new knowledge node in the Kyo Knowledge Catalogue, stored as
    an OKF v0.3 concept file.

    `generated` is always recorded; `sources` (each with a `resource`: a URL,
    a bundle path, or a scope such as "all queries in project X") is
    optional. `stale_after` is the date the content should be checked
    again: an RFC 3339 date-time with an offset, or a date (OKF §5).
    `body` is the node's markdown body; a minimal one is generated from the
    title and description when omitted. `superseded_by` is the id of the
    node that replaces this one, with status "deprecated". `ontology` sets
    `x-kyo-ontology` (mapping with `scheme`, `concept_uri`, and optional
    `in_scheme`). `links` connects the node to those it relates to, as
    link_kyo_nodes does; if a target doesn't exist, nothing is created.
    The answer names close existing nodes, if there are any.
    """
    parsed_sources = _parse_sources(sources) if sources else []
    try:
        wanted = [NewLink.model_validate(link) for link in links or []]
    except ValidationError as e:
        raise ToolError(f"Invalid link: {e}") from e
    parsed_ontology = _parse_ontology(ontology) if ontology is not None else None

    def _create() -> tuple[OKFConcept, Dict[str, Any]]:
        with store.locked():
            store.refresh()
            try:
                entries = store.link_entries(
                    [
                        (resolve_name(link.target_id), link.relation_type)
                        for link in wanted
                    ]
                )
            except KeyError as e:
                raise ToolError(f"{e.args[0]}. Nothing was created.") from e
            replacement = (
                _replacement_path("", superseded_by) if superseded_by else None
            )
            okf_schema = OKFConcept(
                id=new_node_id(),
                type=concept_type,
                title=title,
                description=description,
                resource={"uri": resource_uri} if resource_uri else None,
                tags=tags or [],
                status=status,
                superseded_by=replacement,
                stale_after=stale_after,
                generated=GeneratedInfo(by=GENERATOR, at=now_iso()),
                verified=None,  # Explicitly unverified on creation
                sources=parsed_sources,
                ontology=parsed_ontology,
            )
            markdown_body = body or f"# {title}\n\n{description}\n"
            # create=True: an id collision must fail, never overwrite.
            saved = store.save_concept(
                okf_schema.model_dump(mode="python"),
                markdown_body,
                create=True,
                kyo_links=entries,
                _refresh=False,
            )
            return okf_schema, saved

    okf_schema, saved = await _blocking(_create)
    file = store.concept_file(saved["bundle_path"])
    linked = f" | Links: {len(saved['file_links'] or [])}" if wanted else ""
    return (
        f"Node created successfully: {okf_schema.id} ({okf_schema.title}) | "
        f"Trust Tier: Unverified{linked} | File: {file}{_close_note(saved['id'])}"
    )


def _close_note(node_id: str) -> str:
    """Nodes to link the new one to, or to update instead of keeping both.
    The node is already written, so a failure here is only logged."""
    try:
        close = close_concepts(node_id)
    except sqlite3.Error:
        logging.getLogger("kyo").exception("Looking for close nodes failed")
        return ""
    if not close:
        return ""
    return (
        "\nClose existing nodes, not linked to it. Link those it relates to. If "
        "one already covers this, update that one and retire this one:\n"
        + "\n".join(f"- {_name(c['id'])} ({one_line(c['title'])})" for c in close)
    )


def _partial_node(node: Dict[str, Any], wanted: List[str]) -> str:
    """The parts of a node under the `wanted` headings, with what a reader
    needs to judge them: its state, description, intro, and what is missing."""
    body = node.get("body_text") or ""
    try:
        selected, left_out = select_sections(node["id"], body, wanted)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc

    status = node.get("status") or "stable"
    if node.get("superseded_by"):
        status += f", superseded by {node['superseded_by']}"
    lines = [
        f"**{node.get('title') or node['id']}** ({node['type']}, {status})",
        f"Revision: {node['file_stamp']['sha256']}",
        f"ID: `{node.get('bundle_path') or node['id']}` | Trust: {_tier(node)} | "
        f"Changed: {(node.get('generated') or {}).get('at') or 'unknown'}",
    ]
    if freshness(node.get("stale_after")) != "fresh":
        lines.append(f"Stale: past or malformed stale_after {node['stale_after']}")
    if (node.get("metadata") or {}).get(KYO_CONFLICTS_KEY):
        lines.append("Unsettled sync conflicts: read the whole node.")
    if node.get("description"):
        lines.append(f"Description: {one_line(node['description'])}")
    if left_out:
        lines.append(
            "PARTIAL: to change this node, use update_kyo_node with old_text and "
            "new_text, never body. Left out: " + "; ".join(left_out)
        )
    return "\n".join(lines) + "\n---\n" + selected


@kyo_tool(title="Read a node", read_only=True)
async def get_kyo_node(
    node_id: str,
    format: Literal["markdown", "turtle"] = "markdown",
    sections: Optional[List[str]] = None,
) -> str:
    """Get a node as its OKF concept file, exactly as stored (followed by a
    summary of its links), or as Turtle RDF. `node_id`, here and in every
    tool, is the ID that search shows (`decision/use-postgres`) or a `kyo-`
    id. Prefer the first: the user can read it.

    For a large node, `sections` reads only the parts under those headings
    (subsections included), with the node's description, state and intro, and
    names the headings left out. search_knowledge shows which sections of a
    large node matched; an empty list shows the headings alone."""
    node = _require_node(node_id)
    if sections is not None:
        if format != "markdown":
            raise ToolError("sections only works with the markdown format.")
        return _partial_node(node, sections)
    concept = OKFConcept.model_validate(node)

    if format == "turtle":
        return export_to_rdf_turtle(
            concept_id=node_id,
            concept_type=concept.type,
            title=concept.title or "",
            description=concept.description or "",
            ontology=concept.ontology,
            tags=concept.tags,
            links=get_links(node_id, direction="out"),
        )

    output = store.read_concept_file(node_id) or concept.to_markdown(
        node.get("body_text") or ""
    )
    output += f"\n<!-- file: {store.concept_file(node['bundle_path'])} -->\n"
    output += f"<!-- Revision: {node['file_stamp']['sha256']} -->\n"
    links = get_links(node_id)
    if links:
        output += "\n## Links\n\n"
        for link in links:
            source, target = _name(link["source_id"]), _name(link["target_id"])
            output += f"- {source} -[{link['relation_type']}]-> {target}\n"
    return output


@mcp.tool(
    title="Update a node",
    annotations=_annotations("Update a node", destructive=True, idempotent=True),
)
@_takes_paths
async def update_kyo_node(
    node_id: str,
    title: Optional[str] = None,
    description: Optional[str] = None,
    resource_uri: Optional[str] = None,
    concept_type: Optional[str] = None,
    tags: Optional[list[str]] = None,
    status: Optional[ConceptStatus] = None,
    stale_after: Optional[str] = None,
    body: Optional[str] = None,
    superseded_by: Optional[str] = None,
    sources: Optional[List[Dict[str, Any]]] = None,
    ontology: Optional[Dict[str, Any]] = None,
    conflicts_settled: bool = False,
    old_text: Optional[str] = None,
    new_text: Optional[str] = None,
    expected_revision: Optional[str] = None,
) -> str:
    """Update some fields of an existing node; omitted fields are unchanged.
    Pass an empty string for resource_uri, stale_after or superseded_by to
    remove it, an empty list for tags or sources to remove them all, and an
    empty mapping `{}` for ontology to remove it. To retire a node, set
    status "deprecated" and superseded_by to the id of the node that
    replaces it (OKF §5.4).

    Pass `expected_revision` from get_kyo_node to reject concurrent edits.
    `body` replaces the whole body. To change part of it, pass `old_text`,
    copied exactly from the body and found in it only once, and `new_text`
    to put in its place (an empty string deletes it).

    Changing the content (title, description, type or body) refreshes the
    `generated` stamp, and a review made before it no longer counts toward
    the trust tier (OKF §5.3). Changing only tags, status, resource,
    stale_after, superseded_by, sources or ontology keeps both. Verification
    history is kept.

    A node whose file has `x-kyo-conflicts` was changed on two devices at
    once: each entry holds the text that was kept and the other version. Put
    whatever is right from both in the node, then pass conflicts_settled=True
    (alone if what was kept is right) to remove the entries.

    The node's file keeps its path when its title or type changes; use
    move_kyo_node to move it.
    """
    if (old_text is None) != (new_text is None):
        raise ToolError("Pass old_text and new_text together.")
    if old_text is not None:
        if body is not None:
            raise ToolError("Pass either body or old_text and new_text, not both.")
        if not old_text or old_text == new_text:
            raise ToolError("old_text must be non-empty and differ from new_text.")

    requested = {
        "title": title,
        "description": description,
        "type": concept_type,
        "tags": tags,
        "status": status,
    }
    changes: Dict[str, Any] = {k: v for k, v in requested.items() if v is not None}
    # None leaves these unchanged; "" / [] / {} clears them.
    if resource_uri is not None:
        changes["resource"] = {"uri": resource_uri} if resource_uri else None
    if stale_after is not None:
        changes["stale_after"] = stale_after or None
    if sources is not None:
        changes["sources"] = [
            s.model_dump(exclude_none=True) for s in _parse_sources(sources)
        ]
    if ontology is not None:
        parsed_ontology = _parse_ontology(ontology)
        changes["ontology"] = (
            parsed_ontology.model_dump(exclude_none=True) if parsed_ontology else None
        )

    def _update() -> Dict[str, Any]:
        with store.locked():
            store.refresh()
            try:
                store.check_revision(_require_node(node_id), expected_revision)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            local_changes = dict(changes)
            if superseded_by is not None:
                local_changes["superseded_by"] = (
                    _replacement_path(node_id, superseded_by) if superseded_by else None
                )
            new_body = body
            if old_text is not None and new_text is not None:
                try:
                    new_body = replace_once(
                        node_id,
                        _require_node(node_id).get("body_text") or "",
                        old_text,
                        new_text,
                    )
                except ValueError as exc:
                    raise ToolError(str(exc)) from exc
            if not local_changes and new_body is None and not conflicts_settled:
                raise ToolError("Nothing to update: pass at least one field.")
            if new_body is not None or {"title", "description", "type"} & set(
                local_changes
            ):
                # §5.2: generated.at is the last meaningful change to the content.
                local_changes["generated"] = {"by": GENERATOR, "at": now_iso()}
            current = get_concept_by_id(node_id)
            if current is None:
                raise ToolError(f"Node {node_id} not found in catalogue.")
            if conflicts_settled:
                settled = store.settle_conflicts(
                    node_id,
                    local_changes,
                    new_body,
                    expected_revision=current["file_stamp"]["sha256"],
                )
                assert settled is not None  # it was there a moment ago, locked
                return settled
            merged = {**current, **local_changes, "id": node_id}
            return store.save_concept(merged, new_body, _refresh=False)

    updated = await _blocking(_update)
    output = f"Node {node_id} updated ({updated['title']})"
    if {"title", "type"} & set(changes):
        suggested = suggested_path(updated["type"], updated.get("title"), node_id)
        if suggested != updated["bundle_path"]:
            output += (
                f". Its file stays at {updated['bundle_path']}.md; "
                "move_kyo_node moves it to match the new title and type."
            )
    return output


@mcp.tool(
    title="Move a node's file",
    annotations=_annotations("Move a node's file", destructive=True, idempotent=True),
)
@_takes_paths
async def move_kyo_node(node_id: str, new_path: Optional[str] = None) -> str:
    """Move a node's file within the bundle, and rewrite every link and path
    field that pointed at the old path so it reaches the new one.

    With no new_path, the file moves to the path its type and title suggest
    (`<type>/<title>`), as after a retitle or retype. new_path is a concept
    path from the bundle root, such as `decision/use-postgres` (a leading
    `/` and a trailing `.md` are allowed). The node keeps its id."""

    def _move() -> Dict[str, Any]:
        try:
            return store.move_concept(node_id, new_path)
        except KeyError:
            raise ToolError(f"Node {node_id} not found in catalogue.") from None
        except ValueError as e:
            raise ToolError(str(e)) from e

    result = await _blocking(_move)
    if result["from"] == result["to"]:
        return f"Node {node_id} is already at {result['to']}.md; nothing moved."
    updated = result["updated"]
    output = f"Moved {node_id}: {result['from']}.md -> {result['to']}.md"
    if updated:
        output += (
            f"\nRewrote references in {len(updated)} file(s): {', '.join(updated)}"
        )
    if result["skipped"]:
        output += (
            "\nNot rewritten, because their files don't parse just now: "
            f"{', '.join(result['skipped'])}. Their links still point at "
            f"{result['from']}.md: fix those files, then point the links at "
            f"{result['to']}.md."
        )
    return output


@kyo_tool(title="Delete a node", destructive=True, idempotent=True, open_world=True)
async def delete_kyo_node(node_id: str, local_only: bool = False) -> str:
    """Delete a node and every link to or from it, along with what it
    synced to Hindsight and Mnemosyne.

    If the remote delete fails, the node is kept so the delete can be
    retried; local_only=True deletes it locally regardless and leaves any
    synced memories behind.

    Also takes the id of a node already gone from the catalogue because its
    file was deleted, moved, or replaced: its synced memories are then
    removed now instead of on the next sync (or kept, with local_only).
    """
    node = get_concept_by_id(node_id)
    tombstone = get_pending_deletion(node_id)
    if node is None and tombstone is None:
        raise ToolError(f"Node {node_id} not found in catalogue.")
    if local_only:
        if node is not None:
            await _blocking(store.delete_concept, node_id, tombstone=False)
        clear_pending_deletion(node_id)
        return f"Node {node_id} deleted locally; its synced memories were kept"

    bridge = BridgeLayer()
    await _blocking(store.check_delete, node_id)
    result = await bridge.delete_concept_from_memory_systems(node_id)
    if bridge.last_error:
        kept = "Node" if node is not None else "Pending deletion of"
        raise ToolError(
            f"{kept} {node_id} kept: {bridge.last_error}. "
            "Retry, or pass local_only=True to delete it locally only."
        )
    remote = f"hindsight: {result['hindsight']}, mnemosyne: {result['mnemosyne']}"
    clear_pending_deletion(node_id)
    if node is None:
        return f"Removed the synced memories of {node_id}, already gone from the catalogue ({remote})"
    await _blocking(store.delete_concept, node_id, tombstone=False)
    return f"Node {node_id} deleted ({remote})"


@mcp.tool(
    title="Link two nodes",
    annotations=_annotations("Link two nodes", idempotent=True),
)
@_takes_paths
async def link_kyo_nodes(source_id: str, target_id: str, relation_type: str) -> str:
    """Connect two knowledge nodes (create a directed edge), e.g. with
    relation_type 'references' or 'derives_from'."""
    try:
        await _blocking(store.add_link, source_id, target_id, relation_type)
    except KeyError as e:
        raise ToolError(
            f"Node(s) not found in catalogue: {e.args[0].removeprefix('Concept(s) not found: ')}"
        ) from e
    return f"Linked {source_id} -> {target_id} ({relation_type})"


@mcp.tool(
    title="Unlink two nodes",
    annotations=_annotations("Unlink two nodes", destructive=True, idempotent=True),
)
@_takes_paths
async def unlink_kyo_nodes(
    source_id: str, target_id: str, relation_type: Optional[str] = None
) -> str:
    """Remove the link(s) from source to target. Without relation_type,
    every relation between the two (in that direction) is removed. A link
    written in the source's body text stays until the body is edited."""
    removed, in_body = await _blocking(
        store.remove_link, source_id, target_id, relation_type
    )
    note = (
        f"; {source_id}'s body still links to {target_id}, so a "
        "'references' link remains until that text is edited"
        if in_body
        else ""
    )
    if not removed:
        if in_body:
            raise ToolError(f"No typed link from {source_id} to {target_id}{note}.")
        raise ToolError(f"No matching link from {source_id} to {target_id}.")
    return f"Removed {removed} link(s) {source_id} -> {target_id}{note}"


@kyo_tool(title="List a node's links", read_only=True)
async def get_node_links(
    node_id: str, direction: Literal["in", "out", "both"] = "both"
) -> str:
    """List a node's links: outgoing ("out"), incoming ("in"), or both."""
    _require_node(node_id)
    links = get_links(node_id, direction=direction)
    if not links:
        return f"Node {node_id} has no {direction} links."

    titles: Dict[str, str] = {}
    lines = []
    for link in links:
        other = link["target_id"] if link["source_id"] == node_id else link["source_id"]
        if other not in titles:
            concept = get_concept_by_id(other)
            titles[other] = concept["title"] if concept else "?"
        arrow = "->" if link["source_id"] == node_id else "<-"
        lines.append(
            f"{arrow} [{link['relation_type']}] {_name(other)} ({titles[other]})"
        )
    return f"Links for {node_id} ({len(lines)}):\n" + "\n".join(lines)


@kyo_tool(title="Find a path between nodes", read_only=True)
async def find_path(source_id: str, target_id: str, directed: bool = True) -> str:
    """Find the shortest chain of links between two nodes. With
    directed=False, links may be followed in either direction."""
    _require_node(source_id)
    _require_node(target_id)
    graph = build_graph()
    view = graph if directed else graph.to_undirected(as_view=True)
    try:
        path = nx.shortest_path(view, source_id, target_id)
    except nx.NetworkXNoPath:
        return f"No path from {source_id} to {target_id}."

    steps = [f"{_name(path[0])} ({graph.nodes[path[0]]['title']})"]
    for a, b in itertools.pairwise(path):
        # With directed=False a step may follow a link backwards: draw the
        # arrow the way the link actually points.
        forward = graph.get_edge_data(a, b)
        edges = forward or graph.get_edge_data(b, a) or {}
        relation = next(iter(edges.values()), {}).get("type", "?")
        arrow = f"-[{relation}]->" if forward else f"<-[{relation}]-"
        steps.append(f"  {arrow} {_name(b)} ({graph.nodes[b]['title']})")
    return "\n".join(steps)


@kyo_tool(title="Explore a node's neighbourhood", read_only=True)
async def get_neighborhood(
    node_id: str,
    depth: Annotated[
        int, Field(ge=1, le=4, description="Links to follow out from the node")
    ] = 2,
    direction: Literal["in", "out", "both"] = "both",
    limit: Annotated[int, Field(ge=1, le=500, description="Most nodes to list")] = 50,
) -> str:
    """List the nodes within `depth` links of a node, nearest first, with
    the link each was reached by. Use it to explore the cluster around a
    node without knowing what lies at the other end; find_path joins two
    known nodes."""
    concept = _require_node(node_id)
    found = neighborhood(build_graph(), node_id, depth, direction)
    if not found:
        return f"Node {node_id} has no {direction} links."

    lines = [
        f"Neighbourhood of {node_id} ({concept.get('title') or ''}): "
        f"{len(found)} node(s) within {depth} link(s)"
        + (f", the nearest {limit} shown" if len(found) > limit else "")
    ]
    hop = 0
    for entry in found[:limit]:
        if entry["hop"] != hop:
            hop = entry["hop"]
            lines.append(f"Hop {hop}:")
        arrow = (
            f"-[{entry['relation']}]->"
            if entry["direction"] == "out"
            else f"<-[{entry['relation']}]-"
        )
        lines.append(
            f"  {_name(entry['via'])} {arrow} {_name(entry['id'])} ({entry['title']})"
        )
    return "\n".join(lines)


_told_outdated = False


def _outdated_note() -> str:
    """Tell the agent, once in this server's life, that a newer Kyo is in
    use. Only in search results: agents nearly always start there, and other
    tools return a file or JSON as it is."""
    global _told_outdated
    message = "" if _told_outdated else store.outdated()
    if not message:
        return ""
    _told_outdated = True
    return f"Note for the user: {message}\n\n"


def _why(row: Dict[str, Any]) -> str:
    """One line on why a search returned `row` (database.explain_matches)."""
    explained = row["explain"]
    parts = [explained["match"]]
    if explained["fields"]:
        parts[0] += ": " + ", ".join(
            f"{field} ({' '.join(words)})"
            for field, words in explained["fields"].items()
        )
    if explained["unmatched"]:
        parts.append(f"not found: {' '.join(explained['unmatched'])}")
    if old := row.get("replaces"):
        parts.append(
            f"matched as **{old['title']}** (`{_name(old['id'])}`), which it replaces"
        )
    return "; ".join(parts)


@kyo_tool(title="Search the catalogue", read_only=True)
async def search_knowledge(
    search_term: str = "",
    concept_type: str = "all",
    limit: int = 20,
    current_only: bool = False,
    tags: Optional[List[str]] = None,
    status: Optional[str] = None,
    verified_only: bool = False,
    trust_tier: Optional[TrustTier] = None,
    stale_only: bool = False,
    query: str = "",
    explain: bool = False,
) -> str:
    """Full-text search across node titles, descriptions, tags, and bodies,
    ranked by weighted BM25 relevance (title > description > tags > body).
    Nodes matching every word (as a prefix) come first. If there are only a
    few, or none, the closest nodes matching some of the words follow, marked
    "partial match"; much weaker ones are listed last by ID and title only.
    Deprecated nodes come last in each group. An empty search_term lists the most recently updated nodes
    matching the filters.
    `query` is another name for `search_term`; `search_term` wins if both
    are given.

    Filters:
    - `concept_type`: restrict to one type (default "all").
    - `tags`: require every listed tag to be present on the node.
    - `status`: restrict to one status (e.g. "draft", "stable", "deprecated").
    - `verified_only`: only nodes with a current review (Machine-Confirmed or
      Human-Reviewed).
    - `trust_tier`: restrict to an exact trust tier ("Unverified",
      "Machine-Confirmed", or "Human-Reviewed").
    - `stale_only`: only nodes past `stale_after` or with a malformed
      `stale_after`.
    - `current_only`: return only current knowledge (OKF §5.4), replacing
      deprecated nodes with their `superseded_by` successors and omitting
      deprecated nodes without a replacement or unknown statuses.

    A result shows its trust tier only if it has a current review. Results
    show each node's description and, when the query matched in the
    body, a short highlighted match snippet. The answer starts with the total
    number of matches, before `limit`; partial matches are counted apart.
    A large node also shows its size and the sections that matched, which
    get_kyo_node can read alone (`sections`). With `explain`, each result
    also says which words matched in which fields, and which deprecated node
    it replaces."""
    search_term = search_term or query
    matches = query_catalog(
        type_filter=concept_type if concept_type != "all" else None,
        search_term=search_term,
        tags=tags,
        status=status,
        include_snippets=bool(search_term.strip()),
        include_body=False,
        include_partial=True,
    )
    note = ""
    if current_only:
        by_path = {
            r["bundle_path"]: r
            for r in query_catalog(include_body=False)
            if r.get("bundle_path")
        }
        fallback = allows_root_fallback(declared_version(store.bundle_dir()))
        current: List[Dict[str, Any]] = []
        replaced = 0
        for row in matches:
            final = _superseded(row, by_path, root_fallback=fallback)
            if final is not row:
                replaced += 1
                final = {
                    **final,
                    "partial_match": row["partial_match"],
                    "_score": row["_score"],
                    "replaces": {"id": row["id"], "title": row["title"]},
                }
            if _is_current(final) and all(final["id"] != r["id"] for r in current):
                current.append(final)
        matches = current
        if replaced:
            note = f" ({replaced} deprecated match(es) replaced by their successors)"
    if verified_only:
        matches = [r for r in matches if _tier(r) != "Unverified"]
    if trust_tier is not None:
        matches = [r for r in matches if _tier(r) == trust_tier]
    if stale_only:
        matches = [r for r in matches if freshness(r.get("stale_after")) != "fresh"]

    results = first_matches(matches, max(1, limit))
    if explain:
        explain_matches(results, search_term)
    partial = sum(r["partial_match"] for r in matches)
    if partial:
        note = f", and {partial} matching only some of the words{note}"

    output = _outdated_note() + (
        f'Found {len(matches) - partial} result(s) for: "{search_term}"{note}; '
        f"showing {len(results)}\n---\n"
    )
    # Weak matches are rarely what was wanted, so they cost a line, not an
    # entry. An agent can still open one without searching again.
    weak = [] if explain else [r for r in results if r.get("weak_match")]
    for r in results:
        if r in weak:
            continue
        # Most nodes are unverified, so only a review is worth a badge.
        tier = _tier(r)
        badge = f"[{tier}] " if tier != "Unverified" else ""
        state = freshness(r.get("stale_after"))
        stale = {
            "fresh": "",
            "stale": "[Stale] ",
            "malformed": "[Stale: bad stale_after] ",
        }[state]
        row_status = r.get("status", "stable")
        if row_status == "deprecated" and r.get("superseded_by"):
            row_status += f", superseded by {r['superseded_by']}"
        output += (
            f"{badge}{stale}**{r['title']}** ({r['type']}, {row_status})"
            f"{' [partial match]' if r['partial_match'] else ''}\n"
            f"ID: `{r.get('bundle_path') or r['id']}`\nTags: {', '.join(r.get('tags', []))}\n"
        )
        description = _preview_description(r.get("description"))
        if description:
            output += f"Description: {description}\n"
        snippet = _useful_snippet(r)
        if snippet:
            output += f"Match: {snippet}\n"
        if r.get("body_chars"):
            output += f"Size: about {r['body_chars'] // 4} tokens"
            headings = r["match_sections"][:_MAX_SECTIONS_SHOWN]
            if headings:
                output += "; matches in sections: " + "; ".join(headings)
            output += "\n"
        if explain:
            output += f"Why: {_why(r)}\n"
        output += "\n"

    if weak:
        output += "Weaker partial matches:\n"
        for r in weak:
            old = " (deprecated)" if r.get("status") == "deprecated" else ""
            output += f"- `{r.get('bundle_path') or r['id']}` {r['title']}{old}\n"
    return output


@kyo_tool(title="Catalogue overview and tags", read_only=True)
async def catalogue_stats(tag_limit: int = 50) -> str:
    """Overview of the catalogue: concept and link totals, counts by type,
    status, trust tier and freshness, and the most-used tags. Useful for
    discovering the catalogue's taxonomy before searching or creating nodes."""
    stats = get_catalogue_stats(tag_limit=tag_limit)
    lines = [
        f"Kyo: {VERSION}",
        f"Catalogue: {store.bundle_dir()}",
        f"Concepts: {stats['concepts']} | Links: {stats['links']}",
    ]
    if stats["types"]:
        lines.append(f"\nTypes ({len(stats['types'])}):")
        lines += [f"  - {name}: {count}" for name, count in stats["types"].items()]
    if stats["statuses"]:
        lines.append("\nStatuses:")
        lines += [f"  - {name}: {count}" for name, count in stats["statuses"].items()]
    lines.append("\nTrust tiers:")
    lines += [f"  - {name}: {count}" for name, count in stats["trust_tiers"].items()]
    lines.append("\nFreshness:")
    lines += [f"  - {name}: {count}" for name, count in stats["freshness"].items()]
    shown_tags = len(stats["tags"])
    total_tags = stats["total_tags"]
    lines.append(f"\nTags ({total_tags} unique; showing {shown_tags}):")
    if stats["tags"]:
        lines += [f"  - {tag}: {count}" for tag, count in stats["tags"].items()]
    else:
        lines.append("  (none)")
    return "\n".join(lines)


class VerificationConfirmation(BaseModel):
    """What the human fills in to confirm a review (elicitation form)."""

    reviewed: bool = Field(
        description="I have reviewed this node's content and it is correct"
    )
    reviewer: str = Field(description="Your name, recorded as human:<name>")


def _can_elicit(ctx: Context) -> bool:
    elicitation = getattr(ctx.client_capabilities, "elicitation", None)
    return elicitation is not None and (
        elicitation.form is not None or elicitation.url is None
    )


_review_revision: ContextVar[str] = ContextVar("review_revision")


async def _confirm_review(
    node_id: str, ctx: Context
) -> Optional[Elicit[VerificationConfirmation]]:
    """Refresh and validate the node before prompting the user, so a missing
    node fails without prompting and an externally added file shows its real
    title; returns None if the client can't elicit."""
    await _blocking(store.refresh)
    node = _require_node(resolve_name(node_id))
    if not _can_elicit(ctx):
        return None
    revision = node["revision"]
    _review_revision.set(revision)
    return Elicit(
        f'Mark "{node.get("title") or node_id}" ({node_id}) as reviewed by you? '
        f"Its trust tier becomes Human-Reviewed. Revision {revision}.",
        VerificationConfirmation,
    )


ReviewAnswer = Optional[
    AcceptedElicitation[VerificationConfirmation]
    | DeclinedElicitation
    | CancelledElicitation
]


@kyo_tool(title="Record a human review")
async def verify_kyo_node(
    node_id: str, answer: Annotated[ReviewAnswer, Resolve(_confirm_review)]
) -> str:
    """Mark a node as human-verified, shifting its trust tier to
    'Human-Reviewed' (OKF §5.3).

    This asks the user to confirm in the client (MCP elicitation): the user,
    not the calling agent, attests to the review and gives the reviewer's
    name. It fails if the client can't ask, or the user declines; the user
    can then run `kyo-cli verify_concept <node_id>` instead."""
    _require_node(node_id)
    fallback = f"run `kyo-cli verify_concept {node_id}` in a terminal instead"
    # A resolver that returns a plain value (None here: the client can't
    # ask) reaches the tool as an accepted answer carrying that value.
    if answer is None or (
        isinstance(answer, AcceptedElicitation) and answer.data is None
    ):
        raise ToolError(
            "Verifying needs the user's confirmation, and this client can't "
            f"ask for it (no form elicitation); {fallback}."
        )
    if not isinstance(answer, AcceptedElicitation) or not answer.data.reviewed:
        raise ToolError(
            f"Not verified: the user didn't confirm. To verify, {fallback}."
        )
    actor = answer.data.reviewer.strip().removeprefix("human:")
    if not actor:
        raise ToolError("Not verified: no reviewer name was given.")
    event = {"by": actor, "at": now_iso()}
    try:
        saved = await _blocking(
            store.verify_concept,
            node_id,
            event,
            expected_revision=_review_revision.get(_require_node(node_id)["revision"]),
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    if not saved:
        raise ToolError(f"Node {node_id} not found in catalogue.")
    return f"Node {node_id} marked as **Human-Reviewed** by human:{actor}"


@kyo_tool(title="Trust and freshness of a node", read_only=True)
async def get_node_trust_status(node_id: str) -> str:
    """Retrieve the full trust and provenance metadata for a node."""
    r = _require_node(node_id)
    stale_after = r.get("stale_after")
    state = {
        "fresh": "Fresh",
        "stale": "Stale (check the content again)",
        "malformed": "Stale (stale_after doesn't parse, so it is never fresh)",
    }[freshness(stale_after)]
    generated = r.get("generated") or {}
    verified = r.get("verified") or []
    current = current_verifications(verified, generated, r.get("revision"))
    earlier = [v for v in current_verifications(verified) if v not in current]
    reviews = ", ".join(f"{v['by']} at {v['at']}" for v in current) or "none current"
    if earlier:
        reviews += (
            f"; {len(earlier)} earlier review(s) predate the last change and "
            "don't count: " + ", ".join(f"{v['by']} at {v['at']}" for v in earlier)
        )
    status = r.get("status", "stable")
    if status not in STATUSES:
        status += " (not a known status, so not current knowledge)"
    elif status == "deprecated":
        status += f", superseded by {r.get('superseded_by') or 'nothing named'}"

    return f"""
Node: {r["title"]} (ID: {node_id})
Trust Tier: {_tier(r)}
Status: {status}
Freshness: {state} (stale after: {stale_after or "never"})
Generated By: {generated.get("by", "N/A")} at {generated.get("at", "N/A")}
Verified By: {reviews}
Sources: {len(r.get("sources", []))} attached.
    """.strip()


@kyo_tool(title="Sync a node to Mnemosyne", idempotent=True, open_world=True)
async def sync_to_mnemosyne(node_id: str) -> str:
    """Sync a knowledge node to Mnemosyne for spaced repetition.

    This moves the concept into a spaced repetition system for long-term retention.
    """
    concept = OKFConcept.model_validate(_require_node(node_id))
    bridge = BridgeLayer()
    if not await bridge.sync_concept_to_mnemosyne(concept):
        raise ToolError(f"Failed to sync {node_id} to Mnemosyne: {bridge.last_error}")
    return f"Synced {node_id} ({concept.title}) to Mnemosyne for spaced repetition"


@kyo_tool(title="Sync a node to Hindsight", idempotent=True, open_world=True)
async def sync_to_hindsight(node_id: str) -> str:
    """Queue a knowledge node for Hindsight fact extraction: its title,
    description, tags and markdown body.

    This submits the node asynchronously (Hindsight's own async=true
    retain mode) and returns as soon as it's queued. Fact extraction
    itself can take a long time on a slow or CPU-only LLM backend, so this
    call doesn't wait for it to finish. Use check_hindsight_sync_status
    to find out when extraction has actually completed.
    """
    concept = OKFConcept.model_validate(_require_node(node_id))
    bridge = BridgeLayer()
    if not await bridge.sync_concept_to_hindsight(concept):
        raise ToolError(f"Failed to queue {node_id} for Hindsight: {bridge.last_error}")
    return (
        f"Queued {node_id} ({concept.title}) for Hindsight fact extraction. "
        "Use check_hindsight_sync_status to see when it's done."
    )


@kyo_tool(title="Hindsight sync status", read_only=True, open_world=True)
async def check_hindsight_sync_status(node_id: str) -> str:
    """Check the status of a node's Hindsight fact-extraction sync.

    Call this after sync_to_hindsight to find out whether extraction has
    actually finished, since that call itself only confirms the work was
    queued, not completed.
    """
    _require_node(node_id)
    result = await BridgeLayer().check_hindsight_operation(node_id)
    state = result.get("state")

    if state == "no_operation":
        return f"No Hindsight sync currently pending for {node_id}."
    if state == "completed":
        return f"{node_id} finished Hindsight fact extraction."
    if state in ("pending", "processing"):
        return f"{node_id} is still {state} in Hindsight (operation {result.get('operation_id')})."
    if state in ("failed", "cancelled", "not_found"):
        error = result.get("error")
        suffix = f": {error}" if error else ""
        return (
            f"{node_id}'s Hindsight sync ended in state '{state}'{suffix}. "
            "A fresh sync_to_hindsight call will retry."
        )
    raise ToolError(
        f"Error checking {node_id}'s Hindsight status: {result.get('error')}"
    )


@kyo_tool(title="Recall from Hindsight", read_only=True, open_world=True)
async def recall_from_hindsight(
    query: str, top_k: int = 5, current_only: bool = True
) -> str:
    """Recall memories from Hindsight using semantic search.

    Search across all synced concepts using natural language. By default
    only current knowledge is recalled: memories of a deprecated node, or
    one with a status Kyo doesn't know (§5.4), are left out. Pass
    current_only=False to include them, for example to ask what was
    believed before a node was superseded.
    """
    bridge = BridgeLayer()
    results = await bridge.recall_from_hindsight(query, top_k, current_only)
    if bridge.last_error:
        raise ToolError(f"Error recalling from Hindsight: {bridge.last_error}")
    if not results:
        return f"No results found for: '{query}'"

    output = f"Found {len(results)} result(s) for: '{query}'\n---\n"
    for i, result in enumerate(results, 1):
        content = result.get("content", result.get("text", str(result)))
        output += f"{i}. {content}\n"
    return output


@kyo_tool(title="Materialize Hindsight memories", idempotent=True, open_world=True)
async def materialize_from_hindsight(query: str, top_k: int = 10) -> str:
    """Pull memories back from Hindsight into kyo's local catalogue.

    recall_from_hindsight alone only returns text for one turn; this
    closes the loop so a memory that was synced out and dropped locally
    can become a working kyo node again. A recalled memory that maps back
    to an existing kyo node (via Hindsight provenance metadata) touches
    that node instead of duplicating it; a memory with no such node is
    materialized as a new one.
    """
    bridge = BridgeLayer()
    stats = await bridge.materialize_from_hindsight(query, top_k)
    if bridge.last_error:
        raise ToolError(f"Error materializing from Hindsight: {bridge.last_error}")
    if stats["recalled"] == 0:
        return f"No results found for: '{query}'"
    return (
        f"Recalled {stats['recalled']} memor"
        f"{'y' if stats['recalled'] == 1 else 'ies'} for '{query}': "
        f"{stats['touched']} existing node(s) touched, "
        f"{stats['created']} new node(s) materialized."
    )


_REFLECT_HEARTBEAT_SECONDS = 15.0


async def _run_with_progress(
    coro,
    ctx: Optional[Context],
    label: str,
    interval: Optional[float] = None,
):
    """Await a long-running coroutine while sending periodic MCP progress
    notifications so clients with idle timeouts see that work is still running."""
    if ctx is None:
        return await coro
    step = _REFLECT_HEARTBEAT_SECONDS if interval is None else interval

    async def heartbeat() -> None:
        elapsed = 0.0
        while True:
            await asyncio.sleep(step)
            elapsed += step
            try:
                await ctx.report_progress(
                    progress=elapsed,
                    message=f"{label} ({int(elapsed)}s elapsed)...",
                )
            except Exception:  # noqa: BLE001 - best-effort keepalive
                return

    task = asyncio.create_task(heartbeat())
    try:
        return await coro
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@kyo_tool(title="Hindsight reflection", open_world=True)
async def trigger_reflection(query: str, ctx: Optional[Context] = None) -> str:
    """Trigger reflection in Hindsight to generate insights.

    Ask Hindsight to analyze your knowledge base and generate observations.
    On local LLM backends a reflection can take many minutes; this tool emits
    periodic MCP progress heartbeats while waiting. If your client enforces a
    short hard wall timeout, run `kyo-cli trigger_reflection` in a background
    shell instead.
    """
    bridge = BridgeLayer()
    result = await _run_with_progress(
        bridge.trigger_reflection(query), ctx, "Waiting on Hindsight reflection"
    )
    if bridge.last_error:
        raise ToolError(f"Error triggering reflection: {bridge.last_error}")
    if not result:
        return "No reflections generated."

    # Hindsight's actual ReflectResponse carries the answer as markdown in
    # `text` (confirmed against its OpenAPI schema); this used to look for
    # "observations"/"insights", which that response never has, so a real
    # reflection always fell through to a raw dict dump below instead of
    # the markdown Hindsight actually generated.
    text = result.get("text")
    if text:
        return f"Reflection on: '{query}'\n---\n{text}"
    return f"Reflection on: '{query}'\n---\n{result}"


@kyo_tool(title="Hindsight consolidation", open_world=True)
async def trigger_consolidation() -> str:
    """Trigger consolidation in Hindsight.

    Strengthen memory associations and organize knowledge.
    """
    bridge = BridgeLayer()
    if not await bridge.trigger_consolidation():
        raise ToolError(f"Failed to trigger consolidation: {bridge.last_error}")
    return "Consolidation triggered successfully"


@kyo_tool(title="Sync everything", destructive=True, idempotent=True, open_world=True)
async def sync_all_to_memory_systems(verify: bool = False) -> str:
    """Sync all knowledge nodes to Mnemosyne and Hindsight.

    Unchanged nodes are skipped. In-flight Hindsight operations are checked
    first, so completed ones are recorded rather than resubmitted.

    Args:
        verify: first check each synced node's Hindsight document (one
            request per node) and resubmit any that is missing or holds
            another version. Skipping relies on kyo's own record, so a
            document deleted on the Hindsight side is otherwise never
            noticed. Also lists the bank and reports documents that no
            node owns, without deleting them.
    """
    bridge = BridgeLayer()
    stats = await bridge.sync_all_concepts(verify=verify)

    output = "Sync completed:\n"
    output += f"  Total concepts: {stats['total']}\n"
    if stats.get("mnemosyne") == "not_installed":
        output += "  Mnemosyne: not installed (install kyo-mcp[mnemosyne]), skipped\n"
    else:
        output += f"  Synced to Mnemosyne: {stats['mnemosyne_success']}\n"
    if stats.get("hindsight") == "not_configured":
        output += (
            "  Hindsight: not configured (HINDSIGHT_API_BASE_URL unset), skipped\n"
        )
    elif stats.get("hindsight") == "unreachable":
        output += f"  Hindsight: skipped. {stats['hindsight_error']}\n"
    else:
        output += f"  Queued or current in Hindsight: {stats['hindsight_success']}\n"
        output += f"  Hindsight extractions completed since last check: {stats['hindsight_completed']}\n"
    if verify and stats.get("hindsight") not in ("not_configured", "unreachable"):
        output += (
            f"  Hindsight documents verified: {stats['hindsight_verified']}, "
            f"missing or another version (resubmitted): {stats['hindsight_stale']}, "
            f"not checkable: {stats['hindsight_unverified']}\n"
        )
        orphans = stats.get("hindsight_orphan_ids")
        if orphans is None:
            output += "  Hindsight documents owned by no node: not checkable\n"
        elif orphans:
            output += (
                f"  Hindsight documents owned by no node (left in place): "
                f"{len(orphans)}: {', '.join(orphans)}\n"
            )
        else:
            output += "  Hindsight documents owned by no node: 0\n"
    if stats["deletions_completed"] or stats["deletions_failed"]:
        output += (
            "  Memories of removed nodes deleted: "
            f"{stats['deletions_completed']} (failed, will retry: "
            f"{stats['deletions_failed']})\n"
        )
    errors = stats.get("errors") or []
    if errors:
        output += f"  Failed ({len(errors)}):\n"
        for err in errors[:10]:
            output += f"  - {err['node_id']} ({err['system']}): {err['error']}\n"
        if len(errors) > 10:
            output += f"  ... and {len(errors) - 10} more\n"
    if bridge.last_error:
        # Some of it failed: report the counts as an error, so the caller
        # can't take a partial sync for a complete one.
        raise ToolError(output + f"  Last error: {bridge.last_error}\n")
    return output


def _format_problems(problems: List[Dict[str, Any]], limit: int = 20) -> str:
    lines = []
    for p in problems[:limit]:
        where = f"{p['path']}:{p['line']}" if p.get("line") else p["path"]
        code = f" {p['code']}" if p.get("code") else ""
        lines.append(f"  - {where}{code}: {p['message']}")
    if len(problems) > limit:
        lines.append(f"  ... and {len(problems) - limit} more")
    return "\n".join(lines)


@kyo_tool(title="Export an OKF bundle", destructive=True, idempotent=True)
async def export_okf_bundle(out_dir: str, overwrite: bool = False) -> str:
    """Write a standalone copy of the catalogue as an OKF v0.3 bundle: the
    store's concept files and assets, copied byte for byte, plus an
    index.md in every directory (docs/SPEC.md §8). The root index.md
    declares okf_version and keeps the store's own bundle metadata.

    out_dir must be missing or empty. With overwrite=True it may instead
    hold a previous Kyo export, whose files are replaced. Output is
    deterministic, so an unchanged catalogue exports to identical files.
    """
    try:
        result = await _blocking(export_bundle, out_dir, overwrite=overwrite)
    except BundleError as e:
        raise ToolError(str(e)) from e
    validation = result["validation"]
    output = (
        f"Exported {result['concepts']} concept(s) to {result['bundle']}\n"
        f"  Index files: {result['index_files']}\n"
        f"  OKF v{validation['okf_version']} conformant: "
        f"{'yes' if validation['conformant'] else 'NO'} "
        f"({len(validation['warnings'])} warning(s))\n"
    )
    if validation["errors"]:
        output += _format_problems(validation["errors"]) + "\n"
    return output


@kyo_tool(title="Import an OKF bundle", destructive=True, idempotent=True)
async def import_okf_bundle(bundle_dir: str) -> str:
    """Copy an OKF bundle's concept files and assets into the catalogue's
    store, byte for byte and at the same paths, then index them. A file whose id (its
    `x-kyo-id`, else one derived from its path) is already in the store
    replaces that concept. Conflicting files and files that aren't concept
    documents are skipped and reported. Broken links are kept as text."""
    try:
        result = await _blocking(import_bundle, bundle_dir)
    except BundleError as e:
        raise ToolError(str(e)) from e
    output = (
        f"Imported {result['concepts']} concept(s) and {result['assets']} "
        f"asset(s) from {result['bundle']}\n"
        f"  Created: {result['created']}, updated: {result['updated']}, "
        f"unchanged: {result['unchanged']}\n"
        f"  Store: {result['store']}\n"
    )
    if result["broken_links"]:
        output += (
            "  Broken links (kept in the text, not linked): "
            f"{len(result['broken_links'])}\n"
        )
    for title, items in (("Skipped files", result["skipped"]),):
        if items:
            output += (
                f"  {title}:\n"
                + "\n".join(f"  - {i['path']}: {i['reason']}" for i in items)
                + "\n"
            )
    if result["warnings"]:
        output += "  Warnings:\n" + _format_problems(result["warnings"]) + "\n"
    return output


# Registered directly, not with kyo_tool: a refresh first would leave this
# reporting a second, no-op pass, and would refuse a mass removal before
# allow_mass_removal could confirm it.
@mcp.tool(
    title="Refresh from the bundle",
    annotations=_annotations(
        "Refresh from the bundle", destructive=True, idempotent=True
    ),
)
async def refresh_okf_bundle(allow_mass_removal: bool = False) -> str:
    """Re-read the catalogue's bundle (its OKF concept files) and report
    what changed: files edited, added, or removed outside Kyo, files that
    don't parse (their last indexed version is kept), and id conflicts.
    Every tool already does this first; use this one to see the report.

    If most of the catalogue's files are gone at once (an unmounted or
    half-synced bundle looks like that), every tool refuses to refresh and
    nothing is removed. Only once you've confirmed the files were deleted
    on purpose, pass allow_mass_removal=True to remove their nodes (their
    synced memories are then deleted on the next sync)."""
    try:
        report = await _blocking(store.refresh, allow_mass_removal=allow_mass_removal)
    except store.MassRemovalError as e:
        raise ToolError(str(e)) from e
    output = (
        f"Bundle: {report['bundle']}\n"
        f"  Re-indexed: {report['indexed']}, removed: {report['removed']}, "
        f"unchanged: {report['unchanged']}, written: {report['written']}\n"
        f"  Broken links (tolerated): {report['broken_links']}\n"
    )
    if report["pending_memory_deletions"]:
        output += (
            "  Removed nodes whose synced memories are still to be deleted: "
            f"{report['pending_memory_deletions']} (deleted on the next "
            "sync_all_to_memory_systems, or now with delete_kyo_node)\n"
        )
    for title, items in (
        ("Errors", report["errors"]),
        ("Warnings", report["warnings"]),
    ):
        if items:
            output += (
                f"  {title}:\n"
                + "\n".join(f"  - {i['path']}: {i['message']}" for i in items)
                + "\n"
            )
    if report["not_concepts"]:
        output += (
            "  Markdown files that aren't concepts (no frontmatter or no "
            f"type), skipped: {', '.join(report['not_concepts'])}\n"
        )
    return output


@kyo_tool(title="Validate an OKF bundle", read_only=True)
async def validate_okf_bundle(bundle_dir: str) -> str:
    """Check a directory against OKF v0.3 with the specification's own
    validator. Errors break conformance (§11.1: frontmatter that isn't a
    YAML mapping or repeats a key, frontmatter on log.md or a non-root
    index.md, bad log date headings). Warnings are values that don't follow
    the spec, such as a malformed timestamp or a path field that resolves
    nowhere. Info needs no fix: stale concepts, reviews older than the last
    change. Each finding carries the validator's code (E/W/I + number)."""
    try:
        result = await _blocking(validate_bundle, bundle_dir)
    except BundleError as e:
        raise ToolError(str(e)) from e
    verdict = "conformant" if result["conformant"] else "NOT conformant"
    declared = result["declared_version"]
    output = (
        f"{bundle_dir}: {verdict} with OKF v{result['okf_version']} "
        f"({result['concepts']} concept(s), {result['files_checked']} file(s) "
        f"checked; declares okf_version {declared or 'none'})\n"
        f"  {len(result['errors'])} error(s), {len(result['warnings'])} "
        f"warning(s), {len(result['info'])} info\n"
    )
    for title, key in (
        ("Errors", "errors"),
        ("Warnings", "warnings"),
        ("Info", "info"),
    ):
        if result[key]:
            output += f"{title}:\n{_format_problems(result[key])}\n"
    return output


@kyo_tool(title="Curation report", read_only=True)
async def lint_catalogue(checks: Optional[List[str]] = None, limit: int = 20) -> str:
    """What in the catalogue needs a person's attention: conflicts left by
    a sync, broken links,
    stale or unreviewed content, reviews older than the last change,
    deprecated nodes with no replacement, duplicates, orphans (no links in
    or out), and nodes without a description or sources. Advice, not
    conformance: see validate_okf_bundle for that.

    `checks` picks some of: unreadable, conflicts, broken_links,
    superseded_by_unresolved, malformed_stale_after, stale,
    review_outdated, deprecated_without_replacement, unknown_status,
    duplicates, similar_titles, orphans, no_description, no_sources,
    unverified, not_concepts. Each check reports its total and up to `limit` nodes."""
    try:
        report = await _blocking(lint_catalogue_report, limit=limit, checks=checks)
    except ValueError as e:
        raise ToolError(str(e)) from e
    output = (
        f"Curation report for {report['bundle']}: {report['concepts']} "
        f"concept(s), {report['findings']} finding(s)\n"
    )
    for name, result in report["checks"].items():
        if not result["total"]:
            continue
        output += f"\n{name} ({result['total']}): {CHECKS[name]}\n"
        for item in result["items"]:
            label = f"{item['id']} {item['path']}" if item.get("id") else item["path"]
            title = f" ({item['title']})" if item.get("title") else ""
            detail = f": {item['detail']}" if item.get("detail") else ""
            output += f"  - {label}{title}{detail}\n"
        if result["total"] > len(result["items"]):
            output += f"  ... and {result['total'] - len(result['items'])} more\n"
    return output


# --- Resources and prompts ----------------------------------------------------
# Resources let a client attach a node or a report to a conversation without a
# tool call; prompts are ready-made tasks a person can pick from the client.
# Both answer through the tools above, which refresh the index first.


@mcp.resource(
    "kyo://node/{node_id}",
    name="node",
    title="Kyo node",
    description="A node's OKF concept file, followed by a summary of its links.",
    mime_type="text/markdown",
)
async def node_resource(node_id: str) -> str:
    return await get_kyo_node(node_id)


@mcp.resource(
    "kyo://lint",
    name="lint",
    title="Curation report",
    description="What in the catalogue needs a person's attention (lint_catalogue).",
    mime_type="text/plain",
)
async def lint_resource() -> str:
    return await lint_catalogue()


@mcp.resource(
    "kyo://stats",
    name="stats",
    title="Catalogue overview",
    description="Totals by type, status, trust tier and freshness, and the top tags.",
    mime_type="text/plain",
)
async def stats_resource() -> str:
    return await catalogue_stats()


@mcp.prompt(
    title="Curate the catalogue",
    description="Work through what the curation report says needs attention.",
)
async def curate_catalogue() -> str:
    report = await lint_catalogue(checks=AGENT_FIXABLE, limit=10)
    return (
        "Help me curate my Kyo catalogue. Here is its curation report:\n\n"
        f"{report}\n"
        "Go through the findings, most urgent first (conflicts, broken links, "
        "then stale content, then the rest). For each node, read it with get_kyo_node and "
        "check its claims against the live system or the source it cites. Then "
        "fix it with update_kyo_node, retire it (status deprecated, with "
        "superseded_by when something replaces it), or tell me why it should "
        "stay as it is. For conflicts, x-kyo-conflicts in the node holds both "
        "versions: find out which is right, and update the node with "
        "conflicts_settled=True. For duplicates, keep the fuller one, carry over what "
        "only the other says, and retire the other in its favour. Do the same for "
        "similar_titles if both are about the same thing; if not, retitle one so "
        "they can be told apart. Link an "
        "orphan to the concepts it relates to "
        "(search_knowledge, then link_kyo_nodes). Ask me before deleting "
        "anything. Reviews are mine to give: the review_queue prompt takes me "
        "through the concepts waiting for one."
    )


@mcp.prompt(
    title="Review queue",
    description="Take me through concepts waiting for my review, a few at a time.",
)
async def review_queue(count: int = 5) -> str:
    queue = await _blocking(_review_queue_rows)
    if not queue:
        return (
            "Every current concept in my Kyo catalogue has a human review newer "
            "than its last change. Tell me so; there is nothing to review."
        )
    shown = queue[: max(count, 1)]
    lines = []
    for entry in shown:
        why = (
            "reviewed before, but changed since"
            if entry["reason"] == "changed"
            else "never reviewed"
        )
        lines.append(
            f"- {_name(entry['id'])} ({entry['type']}, {why}, {entry['inbound']} link(s) "
            f"in): {entry['title']}. {one_line(entry['description'])}"
        )
    return (
        f"Take me through reviewing concepts in my Kyo catalogue. {len(queue)} "
        f"current concept(s) wait for a review; these {len(shown)} come first "
        "(changed ones, then those shown in every project, then the kinds that "
        "steer agents, then the most linked-to):\n\n" + "\n".join(lines) + "\n\n"
        "One at a time: read it with get_kyo_node, check its claims against "
        "the live system or the source it cites, and show me a short summary: "
        "what it says, what you checked, and anything wrong or out of date. "
        "If something is wrong, propose the fix and make it with "
        "update_kyo_node once I agree. Then ask whether I've reviewed it. Only "
        "when I say yes, call verify_kyo_node: it asks me to confirm and for "
        "my name, and if it says this client can't ask, give me the "
        "`kyo-cli verify_concept <id>` command to run instead. Never record a "
        "review I haven't confirmed. If I skip one, move on."
    )


def _review_queue_rows() -> List[Dict[str, Any]]:
    store.refresh()
    return review_queue_rows()


@mcp.prompt(
    title="Project briefing",
    description="Brief me on what the catalogue knows about a project.",
)
async def project_briefing(project: str) -> str:
    found = await search_knowledge(tags=[project], current_only=True, limit=30)
    how = f"tagged `{project}`"
    if found.startswith("Found 0 "):
        found = await search_knowledge(search_term=project, current_only=True, limit=30)
        how = f"matching `{project}`"
    return (
        f"Brief me on the project `{project}` from my Kyo catalogue. These are "
        f"the current nodes {how}:\n\n{found}\n"
        "Read the ones that matter with get_kyo_node, and follow their links "
        "to related decisions. Then give me a short "
        "briefing: what the project is, the decisions made and why, the "
        "conventions to follow, known problems and lessons, and anything that "
        "looks stale or contradictory. Cite node ids."
    )


@kyo_tool(title="Briefing for a project tag", read_only=True)
async def get_project_briefing(
    project: str,
    budget: Annotated[int, Field(ge=32)] = 4000,
    include_global: bool = False,
) -> str:
    """Read current guidance for an exact project tag within a character budget. Optionally include global preferences."""
    from kyo_mcp.briefing import briefing

    try:
        return briefing(project, budget, include_global)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@kyo_tool(title="Trace dependency impact", read_only=True)
async def get_dependency_impact(
    node_id: str,
    depth: Annotated[int, Field(ge=1, le=8)] = 3,
    relations: Optional[List[str]] = None,
    limit: Annotated[int, Field(ge=1, le=500)] = 50,
) -> str:
    """List current notes that depend on this node, including one shortest path each. Follows depends_on and derives_from by default."""
    import json

    from kyo_mcp.graph import dependency_impact

    try:
        return json.dumps(
            dependency_impact(node_id, depth, relations, limit), ensure_ascii=False
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False  # any other hostname may resolve off this machine


# Tools that only talk to Hindsight or Mnemosyne. main() leaves them out when
# the corresponding integration isn't configured or installed, so clients
# aren't offered tools that can only fail.
HINDSIGHT_TOOLS = (
    "sync_to_hindsight",
    "check_hindsight_sync_status",
    "recall_from_hindsight",
    "materialize_from_hindsight",
    "trigger_reflection",
    "trigger_consolidation",
)
MNEMOSYNE_TOOLS = ("sync_to_mnemosyne",)

# What `--tools core` offers. Clients that load every tool pay for all the
# schemas in each session, and nearly all calls go to the first five. The
# server's instructions and prompts name the other two.
CORE_TOOLS = (
    "search_knowledge",
    "get_kyo_node",
    "create_kyo_node",
    "update_kyo_node",
    "link_kyo_nodes",
    "lint_catalogue",
    "verify_kyo_node",
)
CORE_NOTE = (
    "\n\nThis server offers only Kyo's core tools. If a tool that a "
    "description mentions is missing, the user can run it with kyo-cli."
)


def forbid_unknown_arguments() -> None:
    """Make every tool reject arguments it doesn't declare. The SDK's
    argument models ignore extra keys, so a misnamed argument (`query` for
    `search_term`, say) vanished and the tool ran on its default, giving a
    plausible but wrong answer. Now the call fails and names the valid
    arguments, and each tool's schema says `additionalProperties: false`.

    `id` is taken for `node_id`, the one wrong name agents do use. The schema
    doesn't mention it."""
    for tool in mcp._tool_manager.list_tools():
        base = tool.fn_metadata.arg_model
        if base.model_config.get("extra") == "forbid":
            continue
        valid = sorted(f.alias or name for name, f in base.model_fields.items())

        def reject_unknown(
            cls: type,
            data: Any,
            _valid: frozenset = frozenset(valid),
            _tool: str = tool.name,
        ) -> Any:
            if isinstance(data, dict):
                if "id" in data and "node_id" in _valid and "id" not in _valid:
                    data = dict(data)
                    given = data.pop("id")
                    if data.setdefault("node_id", given) != given:
                        raise ValueError(
                            f"{_tool} was given two different nodes, as id and "
                            "node_id; pass only node_id"
                        )
                unknown = sorted(set(data) - _valid)
                if unknown:
                    raise ValueError(
                        f"{_tool} has no argument(s) {', '.join(unknown)}; "
                        f"its arguments are: {', '.join(sorted(_valid)) or 'none'}"
                    )
            return data

        strict = type(
            base.__name__,
            (base,),
            {
                "__module__": base.__module__,
                "model_config": ConfigDict(**{**base.model_config, "extra": "forbid"}),
                # pydantic's stubs don't allow the bound defaults that
                # carry each tool's names; pydantic itself calls it fine.
                "_reject_unknown": model_validator(mode="before")(
                    classmethod(reject_unknown)  # pyright: ignore[reportArgumentType]
                ),
            },
        )
        tool.fn_metadata.arg_model = strict
        tool.parameters = strict.model_json_schema(by_alias=True)


forbid_unknown_arguments()


def drop_unconfigured_tools() -> List[str]:
    """Remove tools for memory systems that aren't configured or installed;
    returns the names removed."""
    removed: List[str] = []
    has_hindsight = hindsight_configured()
    has_mnemosyne = mnemosyne_available()
    if not has_hindsight:
        removed.extend(HINDSIGHT_TOOLS)
    if not has_mnemosyne:
        removed.extend(MNEMOSYNE_TOOLS)
    if not has_hindsight and not has_mnemosyne:
        removed.append("sync_all_to_memory_systems")
    for name in removed:
        mcp.remove_tool(name)
    return removed


def keep_core_tools() -> List[str]:
    """Remove every tool that isn't in CORE_TOOLS, and say so in the server's
    instructions; returns the names removed."""
    removed = [
        tool.name
        for tool in mcp._tool_manager.list_tools()
        if tool.name not in CORE_TOOLS
    ]
    for name in removed:
        mcp.remove_tool(name)
    mcp._lowlevel_server.instructions = INSTRUCTIONS + CORE_NOTE
    return removed


def main(argv: Optional[List[str]] = None):
    """Entry point for the Kyo MCP service."""
    import argparse

    parser = argparse.ArgumentParser(description="Kyo MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="Transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address for HTTP transports (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for HTTP transports (default: 8000)",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow an HTTP --host other than loopback. The server has no "
        "authentication: anyone who can reach the port can use every tool, "
        "including reading and writing bundle directories on this machine.",
    )
    parser.add_argument(
        "--tools",
        choices=["all", "core"],
        default="all",
        help="core offers only the tools agents use most: "
        f"{', '.join(CORE_TOOLS)} (default: all)",
    )
    args = parser.parse_args(argv)
    http = args.transport != "stdio"
    if http and not _is_loopback(args.host) and not args.allow_remote:
        # Off loopback the SDK also turns off its DNS-rebinding protection.
        parser.error(
            f"--host {args.host} is not a loopback address, and this server "
            "has no authentication. Bind to 127.0.0.1 (and put an "
            "authenticating proxy in front), or pass --allow-remote."
        )

    logging.basicConfig(level=logging.INFO)
    log = logging.getLogger("kyo")
    if http and not _is_loopback(args.host):
        log.warning(
            f"Serving on {args.host}:{args.port} with no authentication: "
            "anyone who can reach it can use every tool."
        )
    dropped = drop_unconfigured_tools()
    if dropped:
        log.info(f"Unconfigured memory-system tools not offered: {', '.join(dropped)}")
    if args.tools == "core":
        log.info(f"Core tools only; {len(keep_core_tools())} others not offered")
    log.info(f"Starting Kyo Knowledge Catalogue with {args.transport} transport...")
    worker = sync.Worker() if sync.automatic() else None
    if worker:
        worker.start()  # it does nothing until sync is set up
    try:
        if args.transport == "stdio":
            mcp.run(transport="stdio")
        else:
            mcp.run(transport=args.transport, host=args.host, port=args.port)
    finally:
        if worker:
            worker.stop()


if __name__ == "__main__":
    main()
