"""Tests for MCP server tools."""

import re
from unittest.mock import AsyncMock, patch

import pytest
import tests.hindsight_fixtures as hindsight
from kyo_mcp.bridge import BridgeLayer
from kyo_mcp.common import GENERATOR, is_stale
from kyo_mcp.database import get_concept_by_id
from kyo_mcp.mcp_server import (
    VerificationConfirmation,
    catalogue_stats,
    create_kyo_node,
    delete_kyo_node,
    find_path,
    get_kyo_node,
    get_neighborhood,
    get_node_links,
    get_node_trust_status,
    link_kyo_nodes,
    move_kyo_node,
    search_knowledge,
    trigger_reflection,
    unlink_kyo_nodes,
    update_kyo_node,
    verify_kyo_node,
)
from mcp.server.elicitation import AcceptedElicitation
from mcp.server.mcpserver.exceptions import ToolError


def confirmed(reviewer):
    """The user's answer to verify_kyo_node's confirmation form."""
    return AcceptedElicitation(
        data=VerificationConfirmation(reviewed=True, reviewer=reviewer)
    )


def node_id_of(result: str) -> str:
    """Extract the id from "Node created successfully: <id> (<title>) | ..."."""
    return re.search(r"successfully: (\S+) \(", result).group(1)


def path_of(node_id):
    from kyo_mcp.database import get_concept_by_id

    return get_concept_by_id(node_id)["bundle_path"]


async def make_node(title: str, **kwargs) -> str:
    return node_id_of(
        await create_kyo_node(
            title=title, description=kwargs.pop("description", "Test"), **kwargs
        )
    )


class TestCreateKyoNode:
    @pytest.mark.asyncio
    async def test_create_node(self):
        result = await create_kyo_node(
            title="Test Node",
            description="A test node",
            concept_type="concept",
        )
        assert "Node created successfully" in result
        assert "kyo-" in result

    @pytest.mark.asyncio
    async def test_create_node_with_tags(self):
        node_id = await make_node("Tagged Node", tags=["test", "example"])
        assert get_concept_by_id(node_id)["tags"] == ["test", "example"]

    @pytest.mark.asyncio
    async def test_create_node_with_source(self):
        node_id = await make_node(
            "Sourced Node",
            sources=[
                {"id": "src-1", "resource": "https://example.com", "title": "Doc"}
            ],
        )
        assert (
            get_concept_by_id(node_id)["sources"][0]["resource"]
            == "https://example.com"
        )

    @pytest.mark.asyncio
    async def test_stale_after_is_persisted(self):
        """Regression: stale_after used to be silently dropped on save."""
        node_id = await make_node("Fresh Until", stale_after="2030-01-01")
        assert get_concept_by_id(node_id)["stale_after"] == "2030-01-01"

    @pytest.mark.asyncio
    async def test_ids_are_unique_across_processes(self):
        """Regression: ids came from the in-memory node count, so two server
        processes sharing a database produced the same id and the second
        create silently overwrote the first node."""
        ids = {await make_node(f"Node {i}") for i in range(20)}
        assert len(ids) == 20
        for node_id in ids:
            assert get_concept_by_id(node_id) is not None


class TestGetKyoNode:
    @pytest.mark.asyncio
    async def test_markdown(self):
        node_id = await make_node("Doc Node", tags=["a"], stale_after="2030-01-01")
        md = await get_kyo_node(node_id)
        assert md.startswith("---\ntype: concept\n")
        assert "stale_after: '2030-01-01'" in md
        assert f"by: {GENERATOR}" in md

    @pytest.mark.asyncio
    async def test_markdown_lists_links(self):
        a = await make_node("A")
        b = await make_node("B")
        await link_kyo_nodes(a, b, "references")
        md = await get_kyo_node(a)
        assert f"{path_of(a)} -[references]-> {path_of(b)}" in md

    @pytest.mark.asyncio
    async def test_turtle(self):
        a = await make_node('A "quoted"')
        b = await make_node("B")
        await link_kyo_nodes(a, b, "references")
        ttl = await get_kyo_node(a, format="turtle")
        assert f"<urn:kyo:{a}> a skos:Concept" in ttl
        assert '"A \\"quoted\\""' in ttl
        assert f"<urn:kyo:relation:references> <urn:kyo:{b}>" in ttl

    @pytest.mark.asyncio
    async def test_missing(self):
        with pytest.raises(ToolError, match="not found"):
            await get_kyo_node("nope")


class TestUpdateAndDelete:
    @pytest.mark.asyncio
    async def test_update_fields(self):
        node_id = await make_node("Old Title")
        await update_kyo_node(node_id, title="New Title", status="deprecated")
        node = get_concept_by_id(node_id)
        assert node["title"] == "New Title"
        assert node["status"] == "deprecated"
        assert node["description"] == "Test"

    @pytest.mark.asyncio
    async def test_update_keeps_verification_history(self):
        node_id = await make_node("Verified Then Edited")
        await verify_kyo_node(node_id, confirmed("alice"))
        await update_kyo_node(node_id, tags=["metadata", "only"])
        assert "Human-Reviewed" in await get_node_trust_status(node_id)

        # OKF v0.3 §5.3: after a content change the review is history, not
        # a current review; alice never read the new text.
        with patch("kyo_mcp.mcp_server.now_iso", return_value="2999-01-01T00:00:00Z"):
            await update_kyo_node(node_id, description="Edited")
        status = await get_node_trust_status(node_id)
        assert "Trust Tier: Unverified" in status
        assert "earlier review(s) predate the last change" in status
        assert [v["by"] for v in get_concept_by_id(node_id)["verified"]] == [
            "human:alice"
        ]

    @pytest.mark.asyncio
    async def test_update_nothing(self):
        node_id = await make_node("Untouched")
        with pytest.raises(ToolError, match="Nothing to update"):
            await update_kyo_node(node_id)

    @pytest.mark.asyncio
    async def test_update_sources_and_ontology_keep_review(self):
        node_id = await make_node(
            "Annotated",
            ontology={"scheme": "SKOS", "concept_uri": "skos:Concept"},
        )
        assert get_concept_by_id(node_id)["ontology"]["concept_uri"] == "skos:Concept"
        await verify_kyo_node(node_id, confirmed("alice"))

        with patch("kyo_mcp.mcp_server.now_iso", return_value="2999-01-01T00:00:00Z"):
            await update_kyo_node(
                node_id,
                sources=[{"resource": "https://example.com/spec", "title": "Spec"}],
                ontology={
                    "scheme": "DublinCore",
                    "concept_uri": "dc:BibliographicResource",
                },
            )
        node = get_concept_by_id(node_id)
        assert [s["resource"] for s in node["sources"]] == ["https://example.com/spec"]
        assert node["ontology"]["concept_uri"] == "dc:BibliographicResource"
        assert "Human-Reviewed" in await get_node_trust_status(node_id)

        await update_kyo_node(node_id, sources=[], ontology={})
        node = get_concept_by_id(node_id)
        assert node["sources"] == []
        assert node["ontology"] is None

        with pytest.raises(ToolError, match="Invalid ontology"):
            await update_kyo_node(node_id, ontology={"scheme": "SKOS"})

    @pytest.mark.asyncio
    async def test_delete_removes_links(self):
        a = await make_node("A")
        b = await make_node("B")
        await link_kyo_nodes(a, b, "references")
        with patch.object(
            BridgeLayer,
            "delete_concept_from_memory_systems",
            AsyncMock(return_value={"hindsight": "deleted", "mnemosyne": "deleted"}),
        ) as remote:
            result = await delete_kyo_node(b)
        remote.assert_awaited_once_with(b)
        assert "hindsight: deleted" in result
        assert get_concept_by_id(b) is None
        assert "no both links" in await get_node_links(a)

    @pytest.mark.asyncio
    async def test_delete_keeps_node_when_remote_delete_fails(self):
        """Deleting locally after a failed remote delete would orphan the
        synced memories, and materialize_from_hindsight would bring the
        node back under a new id."""
        a = await make_node("A")

        async def fail(self, node_id):
            self.last_error = "Hindsight down"
            return {"hindsight": "error", "mnemosyne": "untracked"}

        with patch.object(BridgeLayer, "delete_concept_from_memory_systems", fail):
            with pytest.raises(ToolError, match="Hindsight down"):
                await delete_kyo_node(a)
        assert get_concept_by_id(a) is not None

    @pytest.mark.asyncio
    async def test_delete_local_only_skips_memory_systems(self):
        a = await make_node("A")
        with patch.object(
            BridgeLayer, "delete_concept_from_memory_systems", AsyncMock()
        ) as remote:
            await delete_kyo_node(a, local_only=True)
        remote.assert_not_awaited()
        assert get_concept_by_id(a) is None

    @pytest.mark.asyncio
    async def test_delete_missing(self):
        with pytest.raises(ToolError):
            await delete_kyo_node("nope")


class TestSearchKnowledge:
    @pytest.mark.asyncio
    async def test_search_empty(self):
        result = await search_knowledge(search_term="nonexistent")
        assert "Found 0 result(s)" in result

    @pytest.mark.asyncio
    async def test_search_after_create(self):
        await make_node("Searchable Node")
        result = await search_knowledge(search_term="Searchable")
        assert "Searchable Node" in result

    @pytest.mark.asyncio
    async def test_search_accepts_query_alias(self):
        # Agents tend to send `query`; the server used to drop it silently
        # and list the newest nodes instead.
        from kyo_mcp.mcp_server import mcp

        await make_node("Searchable Node")
        await make_node("Unrelated Node")
        result = await mcp.call_tool(
            "search_knowledge", {"query": "Searchable", "limit": 5}
        )
        text = str(result)
        assert 'for: \\"Searchable\\"' in text or 'for: "Searchable"' in text
        assert "Searchable Node" in text
        assert "Unrelated Node" not in text

    @pytest.mark.asyncio
    async def test_unknown_argument_is_rejected(self):
        from kyo_mcp.mcp_server import mcp

        with pytest.raises(ToolError) as err:
            await mcp.call_tool("search_knowledge", {"q": "Searchable"})
        assert "no argument(s) q" in str(err.value)
        assert "search_term" in str(err.value)

    @pytest.mark.asyncio
    async def test_every_tool_forbids_unknown_arguments(self):
        from kyo_mcp.mcp_server import mcp

        for tool in mcp._tool_manager.list_tools():
            assert tool.parameters.get("additionalProperties") is False, tool.name

    @pytest.mark.asyncio
    async def test_search_term_wins_over_query(self):
        await make_node("Alpha Node")
        await make_node("Beta Node")
        result = await search_knowledge(search_term="Alpha", query="Beta")
        assert "Alpha Node" in result
        assert "Beta Node" not in result

    @pytest.mark.asyncio
    async def test_search_by_type(self):
        await make_node("Type Test", concept_type="dataset")
        result = await search_knowledge(search_term="Type Test", concept_type="dataset")
        assert "dataset" in result

    @pytest.mark.asyncio
    async def test_search_matches_description_and_tags(self):
        await make_node(
            "Plain", description="talks about photosynthesis", tags=["botany"]
        )
        assert "Plain" in await search_knowledge(search_term="photosynthesis")
        assert "Plain" in await search_knowledge(search_term="botany")

    @pytest.mark.asyncio
    async def test_search_survives_fts_syntax(self):
        await make_node('Weird "quote" - AND OR')
        result = await search_knowledge(search_term='"quote" - AND (')
        assert "Found" in result

    @pytest.mark.asyncio
    async def test_limit(self):
        for i in range(5):
            await make_node(f"Many {i}")
        result = await search_knowledge(search_term="Many", limit=2)
        # The total counts every match; the limit cuts what is shown.
        assert "Found 5 result(s)" in result and "showing 2" in result

    @pytest.mark.asyncio
    async def test_search_shows_description_and_body_snippet(self):
        await make_node(
            "Key Rotation",
            description="Steps to rotate release keys safely.",
            body="# Key Rotation\n\nKeep the backup on the offline yubikey before rotating.\n",
        )
        by_title = await search_knowledge(search_term="Key Rotation")
        assert "Description: Steps to rotate release keys safely." in by_title

        by_body = await search_knowledge(search_term="yubikey")
        assert "Description: Steps to rotate release keys safely." in by_body
        assert "Match:" in by_body and "**yubikey**" in by_body

    @pytest.mark.asyncio
    async def test_search_omits_redundant_default_body_snippet(self):
        await make_node(
            "Default Body Note",
            description="Contains unique photosynthesis summary.",
        )
        result = await search_knowledge(search_term="photosynthesis")
        assert "Description: Contains unique photosynthesis summary." in result
        assert "Match:" not in result

    @pytest.mark.asyncio
    async def test_search_structured_filters(self):
        verified_id = await make_node(
            "Verified Note",
            tags=["sec", "ops"],
            status="stable",
            stale_after="2999-01-01",
        )
        await verify_kyo_node(verified_id, confirmed("alice"))
        stale_draft_id = await make_node(
            "Stale Draft",
            tags=["sec"],
            status="draft",
            stale_after="2000-01-01",
        )

        # Search names nodes by path.
        verified_id, stale_draft_id = path_of(verified_id), path_of(stale_draft_id)
        by_tags = await search_knowledge(tags=["sec", "ops"])
        assert verified_id in by_tags and stale_draft_id not in by_tags

        by_status = await search_knowledge(status="draft")
        assert stale_draft_id in by_status and verified_id not in by_status

        by_verified = await search_knowledge(verified_only=True)
        assert verified_id in by_verified and stale_draft_id not in by_verified

        by_tier = await search_knowledge(trust_tier="Unverified")
        assert stale_draft_id in by_tier and verified_id not in by_tier

        by_stale = await search_knowledge(stale_only=True)
        assert stale_draft_id in by_stale and verified_id not in by_stale

    @pytest.mark.asyncio
    async def test_superseded_respects_v03_bundle_root_fallback(self):
        from kyo_mcp import store

        root = store.bundle_dir()
        root.mkdir(parents=True, exist_ok=True)
        (root / "index.md").write_text('---\nokf_version: "0.3"\n---\n')
        (root / "tables").mkdir()
        (root / "metrics").mkdir()
        (root / "tables" / "new.md").write_text(
            "---\ntype: Table\ntitle: New Target\n---\n"
        )
        # Bare path without leading "/" does not resolve from bundle root in v0.3 (§6.2).
        (root / "metrics" / "old.md").write_text(
            "---\ntype: Metric\ntitle: Legacy Metric\nstatus: deprecated\n"
            "superseded_by: tables/new.md\n---\n"
        )
        result = await search_knowledge("Legacy Metric", current_only=True)
        assert "Found 0 result(s)" in result
        assert "New Target" not in result


class TestCatalogueStats:
    @pytest.mark.asyncio
    async def test_catalogue_stats_reports_taxonomy(self):
        a = await make_node("Node A", concept_type="lesson", tags=["kyo", "search"])
        b = await make_node(
            "Node B", concept_type="concept", tags=["kyo"], stale_after="2000-01-01"
        )
        await link_kyo_nodes(a, b, "references")
        await verify_kyo_node(a, confirmed("alice"))

        report = await catalogue_stats(tag_limit=1)
        assert "Concepts: 2 | Links: 1" in report
        assert "lesson: 1" in report and "concept: 1" in report
        assert "Human-Reviewed: 1" in report and "Unverified: 1" in report
        assert "stale: 1" in report
        assert "Tags (2 unique; showing 1):" in report
        assert "- kyo: 2" in report


class TestLinks:
    @pytest.mark.asyncio
    async def test_link_nodes(self):
        a = await make_node("Source")
        b = await make_node("Target")
        result = await link_kyo_nodes(a, b, "references")
        assert f"{a} -> {b}" in result

    @pytest.mark.asyncio
    async def test_link_invalid_nodes(self):
        with pytest.raises(ToolError, match="not found"):
            await link_kyo_nodes("nonexistent", "also-nonexistent", "references")

    @pytest.mark.asyncio
    async def test_link_node_created_elsewhere(self):
        """Regression: link validation used a per-process in-memory graph,
        so nodes created by the CLI or another server process couldn't be
        linked until a restart."""
        from kyo_mcp.database import create_concept

        create_concept({"id": "from-cli", "type": "concept", "title": "CLI Node"})
        a = await make_node("Server Node")
        assert "Linked" in await link_kyo_nodes(a, "from-cli", "references")

    @pytest.mark.asyncio
    async def test_get_links_and_unlink(self):
        a = await make_node("A")
        b = await make_node("B")
        await link_kyo_nodes(a, b, "references")
        assert f"-> [references] {path_of(b)} (B)" in await get_node_links(
            a, direction="out"
        )
        assert f"<- [references] {path_of(a)} (A)" in await get_node_links(
            b, direction="in"
        )
        await unlink_kyo_nodes(a, b)
        assert "no out links" in await get_node_links(a, direction="out")

    @pytest.mark.asyncio
    async def test_unlink_missing(self):
        with pytest.raises(ToolError):
            await unlink_kyo_nodes("x", "y")

    @pytest.mark.asyncio
    async def test_find_path(self):
        a = await make_node("A")
        b = await make_node("B")
        c = await make_node("C")
        await link_kyo_nodes(a, b, "references")
        await link_kyo_nodes(b, c, "derives_from")
        path = await find_path(a, c)
        assert "-[references]->" in path and "-[derives_from]->" in path
        assert "No path" in await find_path(c, a)
        assert "No path" not in await find_path(c, a, directed=False)

    @pytest.mark.asyncio
    async def test_neighborhood_by_hop(self):
        a = await make_node("A")
        b = await make_node("B")
        c = await make_node("C")
        d = await make_node("D")
        await link_kyo_nodes(a, b, "references")
        await link_kyo_nodes(b, c, "derives_from")
        await link_kyo_nodes(d, a, "references")
        text = await get_neighborhood(a)
        a, b, c, d = (path_of(n) for n in (a, b, c, d))
        assert "3 node(s) within 2 link(s)" in text
        hop1, hop2 = text.split("Hop 2:")
        assert f"{a} -[references]-> {b} (B)" in hop1
        assert f"{a} <-[references]- {d} (D)" in hop1
        assert f"{b} -[derives_from]-> {c} (C)" in hop2
        assert c not in await get_neighborhood(a, depth=1)
        assert d not in await get_neighborhood(a, direction="out")

    @pytest.mark.asyncio
    async def test_neighborhood_limit_and_no_links(self):
        a = await make_node("A")
        assert "has no both links" in await get_neighborhood(a)
        for title in ("B", "C", "D"):
            await link_kyo_nodes(a, await make_node(title), "references")
        text = await get_neighborhood(a, limit=2)
        assert "3 node(s) within 2 link(s), the nearest 2 shown" in text
        assert text.count(" -[references]-> ") == 2

    @pytest.mark.asyncio
    async def test_neighborhood_depth_is_bounded(self):
        from kyo_mcp.mcp_server import mcp

        a = await make_node("A")
        with pytest.raises(ToolError):
            await mcp.call_tool("get_neighborhood", {"node_id": a, "depth": 9})
        with pytest.raises(ToolError, match="not found"):
            await get_neighborhood("nonexistent")


class TestVerifyKyoNode:
    @pytest.mark.asyncio
    async def test_verify_node(self):
        node_id = await make_node("Verify Me")
        verify_result = await verify_kyo_node(node_id, confirmed("alice"))
        assert "Human-Reviewed" in verify_result
        assert "human:alice" in verify_result

    @pytest.mark.asyncio
    async def test_verify_prefixed_actor(self):
        """Regression: an already-prefixed actor was stored as human:human:x."""
        node_id = await make_node("Prefixed")
        await verify_kyo_node(node_id, confirmed("human:bob"))
        assert get_concept_by_id(node_id)["verified"][0]["by"] == "human:bob"

    @pytest.mark.asyncio
    async def test_verify_nonexistent(self):
        with pytest.raises(ToolError, match="not found"):
            await verify_kyo_node("nonexistent", confirmed("alice"))


class TestGetNodeTrustStatus:
    @pytest.mark.asyncio
    async def test_unverified_status(self):
        node_id = await make_node("Fresh Node")
        status = await get_node_trust_status(node_id)
        assert "Unverified" in status
        assert "Freshness: Fresh" in status

    @pytest.mark.asyncio
    async def test_verified_status(self):
        node_id = await make_node("Verified Node")
        await verify_kyo_node(node_id, confirmed("bob"))
        assert "Human-Reviewed" in await get_node_trust_status(node_id)

    @pytest.mark.asyncio
    async def test_stale_status(self):
        node_id = await make_node("Old News", stale_after="2000-01-01")
        assert "Freshness: Stale" in await get_node_trust_status(node_id)

    @pytest.mark.asyncio
    async def test_nonexistent_node(self):
        with pytest.raises(ToolError, match="not found"):
            await get_node_trust_status("nonexistent")


class TestTriggerReflection:
    """Hindsight's real ReflectResponse only ever carries a `text` field
    (confirmed against its OpenAPI schema); this tool used to look for
    "observations"/"insights" instead, a shape the real API never
    returns, so a genuine reflection always fell through to a raw dict
    dump. Mocked at the BridgeLayer level (the HTTP call itself is
    covered in test_bridge.py) so this only tests the tool's own
    response-to-text formatting."""

    @pytest.mark.asyncio
    async def test_surfaces_real_text_field(self):
        with patch.object(
            BridgeLayer,
            "trigger_reflection",
            AsyncMock(
                return_value=hindsight.reflect_response("## Findings\n\nIt works.")
            ),
        ):
            output = await trigger_reflection("query")
        assert "## Findings\n\nIt works." in output

    @pytest.mark.asyncio
    async def test_empty_result_reports_no_reflections(self):
        with patch.object(
            BridgeLayer, "trigger_reflection", AsyncMock(return_value={})
        ):
            output = await trigger_reflection("query")
        assert output == "No reflections generated."

    @pytest.mark.asyncio
    async def test_progress_heartbeat_fires_while_waiting(self, monkeypatch):
        import asyncio
        from unittest.mock import MagicMock

        from kyo_mcp import mcp_server

        monkeypatch.setattr(mcp_server, "_REFLECT_HEARTBEAT_SECONDS", 0.01)
        ctx = MagicMock()
        ctx.report_progress = AsyncMock()

        async def slow_reflect(self, query):
            await asyncio.sleep(0.035)
            return hindsight.reflect_response("Done.")

        with patch.object(BridgeLayer, "trigger_reflection", slow_reflect):
            output = await trigger_reflection("query", ctx=ctx)
        assert "Done." in output
        assert ctx.report_progress.await_count >= 1


class TestIsStale:
    def test_values(self):
        assert is_stale(None) is False
        assert is_stale("2000-01-01") is True
        assert is_stale("2999-01-01T00:00:00Z") is False
        # OKF v0.3 §5.5: a value that doesn't parse is never fresh.
        assert is_stale("not a date") is True


class TestResourcesAndPrompts:
    """Clients can attach a node or a report as a resource, and pick ready-made
    tasks as prompts, through the real MCP read path."""

    @pytest.mark.asyncio
    async def test_resources_are_listed(self):
        from kyo_mcp.mcp_server import mcp

        uris = {str(r.uri) for r in await mcp.list_resources()}
        assert {"kyo://lint", "kyo://stats"} <= uris
        templates = {t.uri_template for t in await mcp.list_resource_templates()}
        assert "kyo://node/{node_id}" in templates

    @pytest.mark.asyncio
    async def test_node_resource_is_the_concept_file(self):
        from kyo_mcp.mcp_server import mcp

        node_id = await make_node("Attach Me", description="Read as a resource")
        (content,) = list(await mcp.read_resource(f"kyo://node/{node_id}"))
        assert content.mime_type == "text/markdown"
        assert "title: Attach Me" in content.content
        assert f"x-kyo-id: {node_id}" in content.content

    @pytest.mark.asyncio
    async def test_report_resources(self):
        from kyo_mcp.mcp_server import mcp

        await make_node("Lonely Node")
        (lint,) = list(await mcp.read_resource("kyo://lint"))
        assert "Curation report" in lint.content
        (stats,) = list(await mcp.read_resource("kyo://stats"))
        assert "Concepts: 1 | Links: 0" in stats.content

    @pytest.mark.asyncio
    async def test_curate_prompt_carries_the_report(self):
        from kyo_mcp.mcp_server import mcp

        node_id = await make_node("Lonely")
        result = await mcp.get_prompt("curate_catalogue")
        text = result.messages[0].content.text
        assert "Curation report" in text and "orphans (1)" in text and node_id in text
        # Reviews are a person's; this prompt points to review_queue instead.
        assert "unverified" not in text and "review_queue" in text

    @pytest.mark.asyncio
    async def test_briefing_prompt_by_tag_then_by_text(self):
        from kyo_mcp.mcp_server import mcp

        tagged = await make_node("Tagged Decision", tags=["borealis"])
        result = await mcp.get_prompt("project_briefing", {"project": "borealis"})
        text = result.messages[0].content.text
        assert "tagged `borealis`" in text and path_of(tagged) in text

        untagged = await make_node("Notes on Torii setup")
        result = await mcp.get_prompt("project_briefing", {"project": "torii"})
        text = result.messages[0].content.text
        assert "matching `torii`" in text and path_of(untagged) in text


class TestNodesByPath:
    """Tools take the path that search shows, as well as the id."""

    async def test_read_update_and_link(self):
        a, b = await make_node("Use Postgres"), await make_node("Data store")
        for name in ("concept/use-postgres", "/concept/use-postgres.md", a):
            assert "title: Use Postgres" in await get_kyo_node(name)
        parts = await get_kyo_node(a, sections=[])
        assert "ID: `concept/use-postgres`" in parts and a not in parts
        assert a in await update_kyo_node("concept/use-postgres", tags=["db"])
        await link_kyo_nodes("concept/use-postgres", "concept/data-store", "references")
        assert "Data store" in await get_node_links(a, direction="out")
        await update_kyo_node(
            a, status="deprecated", superseded_by="concept/data-store"
        )
        assert "Data store" in await search_knowledge("postgres", current_only=True)
        third = await make_node("Third", links=[{"target_id": "concept/data-store"}])
        assert "Data store" in await get_node_links(third, direction="out")
        assert b in await delete_kyo_node("concept/data-store", local_only=True)

    async def test_a_file_at_the_root_added_just_now(self):
        from kyo_mcp import store

        await make_node("Other")
        file = store.bundle_dir() / "plain.md"
        file.write_text("---\ntype: note\ntitle: Plain\n---\n")
        assert "title: Plain" in await get_kyo_node("plain")

    async def test_an_unknown_path_is_reported(self):
        with pytest.raises(ToolError, match="concept/nope not found"):
            await get_kyo_node("concept/nope")

    async def test_verify_and_cli(self, capsys):
        from kyo_mcp.cli import run

        await make_node("Use Postgres")
        name = "concept/use-postgres"
        assert "Human-Reviewed" in await verify_kyo_node(name, confirmed("alice"))
        assert await run(["get_concept", name]) == 0
        assert "Use Postgres" in capsys.readouterr().out

    async def test_history_by_id_leaves_the_index_alone(self, capsys):
        from kyo_mcp import cli

        argv = ["history", "show", "kyo-x", "--at", "HEAD"]
        with patch.object(cli, "resolve_name", side_effect=AssertionError) as lookup:
            assert await cli.run(argv) == 1
        assert not lookup.called
        assert "No history" in capsys.readouterr().err


class TestMoveKyoNode:
    @pytest.mark.asyncio
    async def test_retitle_suggests_a_move_and_move_follows(self):
        node = await make_node("Before")
        other = await make_node("Pointer")
        await link_kyo_nodes(other, node, "references")
        hint = await update_kyo_node(node, title="After")
        assert "move_kyo_node" in hint and "concept/before.md" in hint
        assert "move_kyo_node" not in await update_kyo_node(node, tags=["x"])

        result = await move_kyo_node(node)
        assert "concept/before.md -> concept/after.md" in result
        assert other in result
        assert get_concept_by_id(node)["bundle_path"] == "concept/after"
        assert "already at concept/after.md" in await move_kyo_node(node)

    @pytest.mark.asyncio
    async def test_move_errors_are_tool_errors(self):
        node = await make_node("Mine")
        taken = await make_node("Theirs")
        with pytest.raises(ToolError, match="already taken"):
            await move_kyo_node(node, "concept/theirs")
        with pytest.raises(ToolError, match="not found"):
            await move_kyo_node("nonexistent")
        assert get_concept_by_id(taken)["bundle_path"] == "concept/theirs"


def test_server_instructions_name_real_tools():
    """Clients without the skill or the hook get their guidance from here."""
    from kyo_mcp import mcp_server

    text = mcp_server.mcp.instructions or ""
    for tool in ("search_knowledge", "update_kyo_node", "lint_catalogue"):
        assert tool in text and callable(getattr(mcp_server, tool))


class TestLinksOnCreate:
    async def test_links_are_written_in_one_save(self):
        from kyo_mcp import store

        first, second = await make_node("First"), await make_node("Second")
        with patch.object(store, "write_file", wraps=store.write_file) as write:
            node = await make_node(
                "Third",
                links=[
                    {"target_id": first, "relation_type": "depends_on"},
                    {"target_id": second},
                ],
            )
        assert write.call_count == 1
        links = await get_node_links(node, "out")
        assert path_of(first) in links and "depends_on" in links
        assert path_of(second) in links and "references" in links

    async def test_an_unknown_target_creates_nothing(self):
        from kyo_mcp.database import query_catalog

        real = await make_node("Real")
        with pytest.raises(ToolError, match="kyo-missing.*Nothing was created"):
            await make_node(
                "Never", links=[{"target_id": real}, {"target_id": "kyo-missing"}]
            )
        assert [r["id"] for r in query_catalog()] == [real]

    async def test_through_the_protocol(self):
        from kyo_mcp.mcp_server import mcp

        real = await make_node("Real")
        arguments = {"title": "New", "description": "D"}
        result = await mcp.call_tool(
            "create_kyo_node", {**arguments, "links": [{"target_id": real}]}
        )
        assert "Links: 1" in str(result)
        with pytest.raises(ToolError):
            await mcp.call_tool(
                "create_kyo_node", {**arguments, "links": [{"target": real}]}
            )


class TestIdForNodeId:
    async def test_id_is_accepted(self):
        from kyo_mcp.mcp_server import mcp

        node = await make_node("Aliased")
        assert "Aliased" in str(await mcp.call_tool("get_kyo_node", {"id": node}))
        await mcp.call_tool("update_kyo_node", {"id": node, "title": "Renamed"})
        assert (get_concept_by_id(node) or {})["title"] == "Renamed"
        both = {"id": node, "node_id": node}
        assert "Renamed" in str(await mcp.call_tool("get_kyo_node", both))

    async def test_two_different_nodes_are_refused(self):
        from kyo_mcp.mcp_server import mcp

        with pytest.raises(ToolError, match="two different nodes"):
            await mcp.call_tool("get_kyo_node", {"id": "kyo-a", "node_id": "kyo-b"})

    async def test_only_where_there_is_a_node_id(self):
        from kyo_mcp.mcp_server import mcp

        with pytest.raises(ToolError, match=r"no argument\(s\) id"):
            await mcp.call_tool("search_knowledge", {"id": "kyo-a"})


async def test_an_outdated_server_says_so_once(monkeypatch):
    from kyo_mcp import mcp_server, store

    monkeypatch.setattr(mcp_server, "_told_outdated", False)
    await make_node("Findable")
    assert "Note for the user" not in await search_knowledge("Findable")
    store.version_record().write_text("999.0.0\n")
    told = await search_knowledge("Findable")
    assert "999.0.0" in told and "Restart" in told and "Findable" in told
    assert "999.0.0" not in await search_knowledge("Findable")


class TestCloseNodesOnCreate:
    TITLE = "Restarting the sync service hangs"

    async def fill(self):
        """Enough unrelated notes for words to tell notes apart."""
        for n in range(12):
            await make_node(f"Filler{n} topic{n}", description=f"About thing{n}")

    async def create(self, **kwargs):
        return await create_kyo_node(
            title="The sync service hangs on restart",
            description="Stopping it takes a while",
            **kwargs,
        )

    async def test_a_close_node_is_named(self):
        await self.fill()
        close = await make_node(self.TITLE)
        result = await self.create()
        assert (
            f"- {path_of(close)} ({self.TITLE})" in result and result.count("\n- ") == 1
        )
        assert node_id_of(result) != close

    async def test_not_when_linked_retired_or_unrelated(self):
        await self.fill()
        close = await make_node(self.TITLE)
        assert "Close existing" not in await self.create(links=[{"target_id": close}])
        assert "Close existing" not in await create_kyo_node(
            title="Bread needs salt", description="And an oven"
        )

    async def test_a_retired_node_is_not_named(self):
        await self.fill()
        await make_node(self.TITLE, status="deprecated")
        assert "Close existing" not in await self.create()

    async def test_a_failure_does_not_undo_the_create(self):
        import sqlite3

        with patch(
            "kyo_mcp.mcp_server.close_concepts", side_effect=sqlite3.OperationalError
        ):
            result = await self.create()
        assert "created successfully" in result
        assert get_concept_by_id(node_id_of(result))

    async def test_odd_text_is_safe(self):
        await self.fill()
        for title in ('"quoted" AND (NOT', "***", "経 の 糸"):
            assert "created" in await create_kyo_node(title=title, description="x")


async def test_search_shows_a_tier_only_for_a_reviewed_node():
    from kyo_mcp import store

    node = await make_node("Gasket sizes")
    result = await search_knowledge(search_term="gasket")
    assert "\n**Gasket sizes**" in result and "Unverified" not in result
    store.verify_concept(node, {"by": "alice", "at": "2999-01-01T00:00:00Z"})
    store.update_concept(node, {"stale_after": "2000-01-01"})
    result = await search_knowledge(search_term="gasket")
    assert "\n[Human-Reviewed] [Stale] **Gasket sizes**" in result
