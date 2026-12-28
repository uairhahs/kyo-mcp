"""Tool behaviour fixed after the 2026-12 audit: store work off the event
loop, valid ids only, clearing fields, path arrows, and partial syncs
reported as failures."""

import asyncio
import json
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import tests.hindsight_fixtures as hindsight
from kyo_mcp import store
from kyo_mcp.bridge import BridgeLayer
from kyo_mcp.bundle_format import is_valid_kyo_id
from kyo_mcp.cli import run as cli_run
from kyo_mcp.database import first_matches, get_concept_by_id, query_catalog
from kyo_mcp.mcp_server import (
    create_kyo_node,
    find_path,
    link_kyo_nodes,
    search_knowledge,
    sync_all_to_memory_systems,
    update_kyo_node,
)
from mcp.server.mcpserver.exceptions import ToolError


async def make_node(title, **kwargs):
    text = await create_kyo_node(title=title, description="d", **kwargs)
    return text.split("Node created successfully: ")[1].split(" ")[0]


# --- #6: store work doesn't block the event loop -----------------------------


@pytest.mark.asyncio
async def test_waiting_for_the_store_lock_leaves_the_event_loop_free():
    store.refresh()
    held, release = threading.Event(), threading.Event()
    signalled = []

    def holder():  # another writer, holding the store
        with store.locked():
            held.set()
            signalled.append(release.wait(5))

    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while not release.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    async def release_soon():
        await asyncio.sleep(0.3)
        release.set()

    create = asyncio.create_task(make_node("Waits"))
    await asyncio.gather(ticker(), release_soon())
    node_id = await create
    thread.join()
    # Blocked on the lock in the event loop, release_soon couldn't run
    # until the holder gave up on its own after 5 s.
    assert signalled == [True]
    assert ticks >= 10
    assert get_concept_by_id(node_id)


# --- #7: only valid ids are saved ---------------------------------------------


def test_save_concept_rejects_an_id_it_could_never_find_again():
    with pytest.raises(ValueError, match="Invalid concept id"):
        store.save_concept(
            {"id": "bad id/with slash", "type": "concept", "title": "X"}, "x\n"
        )
    assert query_catalog() == []
    assert list(store.bundle_dir().rglob("*.md")) == []


@pytest.mark.asyncio
async def test_materialize_with_an_odd_memory_id_doesnt_duplicate():
    response = MagicMock(status_code=200, text="")
    response.json.return_value = hindsight.recall_response(
        [hindsight.recall_result(id="mem with/odd chars", text="A recalled fact")]
    )
    with patch("httpx.AsyncClient.request", new=AsyncMock(return_value=response)):
        first = await BridgeLayer().materialize_from_hindsight("fact")
        second = await BridgeLayer().materialize_from_hindsight("fact")
    assert first["created"] == 1
    assert second == {"recalled": 1, "touched": 1, "created": 0}
    (row,) = query_catalog()
    assert is_valid_kyo_id(row["id"]) and row["id"].startswith("kyo-recall-")


# --- #8: fields can be cleared ------------------------------------------------


@pytest.mark.asyncio
async def test_empty_string_clears_resource_and_stale_after():
    node_id = await make_node(
        "Clearable", resource_uri="https://example.com", stale_after="2030-01-01"
    )
    await update_kyo_node(node_id, title="Renamed")  # None: unchanged
    row = get_concept_by_id(node_id)
    assert row["resource"]["uri"] == "https://example.com"
    assert row["stale_after"].startswith("2030-01-01")

    await update_kyo_node(node_id, resource_uri="", stale_after="")
    row = get_concept_by_id(node_id)
    assert not row.get("resource") and not row.get("stale_after")
    assert row["title"] == "Renamed"


# --- #9: undirected paths draw arrows the way links point ---------------------


@pytest.mark.asyncio
async def test_undirected_path_shows_backward_links():
    a, b, c = [await make_node(t) for t in ("A", "B", "C")]
    await link_kyo_nodes(a, b, "references")
    await link_kyo_nodes(b, c, "derives_from")
    forward = await find_path(a, c)
    assert "-[references]->" in forward and "-[derives_from]->" in forward
    backward = await find_path(c, a, directed=False)
    assert "<-[derives_from]-" in backward and "<-[references]-" in backward
    assert "]->" not in backward


# --- #10: a partial sync is reported as a failure -----------------------------


def _failing_sync(stats):
    async def sync_all_concepts(self, verify=False):
        self.last_error = "Hindsight API error: 500"
        return stats

    return patch.object(BridgeLayer, "sync_all_concepts", sync_all_concepts)


STATS = {
    "total": 3,
    "mnemosyne_success": 3,
    "hindsight_success": 2,
    "hindsight_completed": 0,
    "hindsight_verified": 0,
    "hindsight_stale": 0,
    "hindsight_unverified": 0,
    "hindsight_orphans": 0,
    "hindsight_orphan_ids": [],
    "deletions_completed": 0,
    "deletions_failed": 0,
}


@pytest.mark.asyncio
async def test_sync_all_tool_errors_with_the_counts():
    with _failing_sync(STATS):
        with pytest.raises(ToolError) as error:
            await sync_all_to_memory_systems()
    assert "Queued or current in Hindsight: 2" in str(error.value)
    assert "Hindsight API error: 500" in str(error.value)


@pytest.mark.asyncio
async def test_cli_sync_all_reports_last_error_and_keeps_exit_zero(capsys):
    # pi's kyo_sync_all treats a non-zero exit as a failure with no counts.
    with _failing_sync(STATS):
        assert await cli_run(["sync_all"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["last_error"] == "Hindsight API error: 500"
    assert out["hindsight_success"] == 2


def _sync(stats):
    async def sync_all_concepts(self, verify=False):
        self.last_error = None
        return stats

    return patch.object(BridgeLayer, "sync_all_concepts", sync_all_concepts)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ids, line",
    [
        (
            ["a1", "b2"],
            "Hindsight documents owned by no node (left in place): 2: a1, b2",
        ),
        ([], "Hindsight documents owned by no node: 0"),
        (None, "Hindsight documents owned by no node: not checkable"),
    ],
)
async def test_sync_all_tool_reports_orphans_on_verify(ids, line):
    stats = {
        **STATS,
        "hindsight_orphans": None if ids is None else len(ids),
        "hindsight_orphan_ids": ids,
    }
    with _sync(stats):
        assert line in await sync_all_to_memory_systems(verify=True)
        assert "owned by no node" not in await sync_all_to_memory_systems()


class TestPartialMatches:
    """Concepts matching only some of the words, next to full matches."""

    @pytest.fixture
    def keep_weak(self, monkeypatch):
        """Show weak partial matches in full, for tests of the other rules."""
        monkeypatch.setattr("kyo_mcp.database._PARTIAL_SHARE", 0.0)

    async def _nodes(self):
        await create_kyo_node(
            title="Shopping list", description="widget, tea, calibration weights"
        )
        await create_kyo_node(
            title="Calibration guide", description="How to do it", tags=["guide"]
        )

    async def test_follow_a_full_match(self, keep_weak):
        await self._nodes()
        out = await search_knowledge(search_term="widget calibration")
        assert "Found 1 result(s)" in out and "and 1 matching only some" in out
        assert out.index("Shopping list") < out.index("Calibration guide")
        assert out.count("[partial match]") == 1

    async def test_survive_filters_that_remove_every_full_match(self):
        await self._nodes()
        (guide,) = query_catalog(tags=["guide"])
        store.save_concept(
            {
                **guide,
                "verified": [{"by": "human:a", "at": "2099-01-01T00:00:00+00:00"}],
            }
        )
        out = await search_knowledge(
            search_term="widget calibration", verified_only=True
        )
        assert "Calibration guide" in out and "Shopping list" not in out

    async def test_only_fill_a_short_list(self):
        await self._nodes()
        for i in range(8):
            await create_kyo_node(title=f"Widget {i}", description="x")
        out = await search_knowledge(search_term="widget calibration", limit=20)
        assert "showing 5" in out
        out = await search_knowledge(search_term="widget calibration", limit=2)
        assert "showing 2" in out

    async def test_much_weaker_ones_are_listed_by_title(self):
        await create_kyo_node(title="Widget calibration", description="x")
        await create_kyo_node(title="Calibration steps", description="x")
        await create_kyo_node(
            title="Shopping",
            description="Weekly",
            body="Bread, a widget. " + "Milk. " * 200,
        )
        for i in range(12):
            await create_kyo_node(title=f"Note {i}", description="Other things")
        (shopping,) = query_catalog(search_term="bread")
        term = "widget calibration torque"
        out = await search_knowledge(search_term=term)
        assert "**Calibration steps**" in out
        assert out.endswith(
            f"Weaker partial matches:\n- `{shopping['bundle_path']}` Shopping\n"
        )
        assert "Weekly" not in out
        assert "Weekly" in await search_knowledge(search_term=term, explain=True)
        # On its own it is the best match there is, so it is shown in full.
        out = await search_knowledge(search_term="bread torque")
        assert "**Shopping**" in out and "Weaker" not in out

    async def test_a_deprecated_node_does_not_set_the_bar(self):
        def row(node_id, status, score):
            return {
                "id": node_id,
                "status": status,
                "partial_match": True,
                "_score": score,
            }

        rows = [row("a", "stable", 2.0), row("b", "stable", 0.9)]
        rows.append(row("c", "deprecated", 9.0))
        shown = first_matches(rows)
        assert [r["id"] for r in shown if r.get("weak_match")] == ["b"]
        assert len(shown) == 3 and all("_score" not in r for r in shown)

    async def test_a_successor_keeps_the_mark(self, keep_weak):
        await self._nodes()
        (guide,) = query_catalog(tags=["guide"])
        await create_kyo_node(title="New manual", description="Replaces it")
        (new,) = query_catalog(search_term="manual")
        await update_kyo_node(guide["id"], status="deprecated", superseded_by=new["id"])
        out = await search_knowledge(
            search_term="widget calibration", current_only=True
        )
        (line,) = [x for x in out.splitlines() if "New manual" in x]
        assert line.endswith("[partial match]")

    async def test_deprecated_nodes_come_last_in_each_group(self):
        for status in ("deprecated", "stable"):
            for title in ("Widget calibration", "Widget"):
                await create_kyo_node(title=title, description="x", status=status)
        rows = query_catalog(search_term="widget calibration", include_partial=True)
        assert [(r["partial_match"], r["status"]) for r in rows] == [
            (False, "stable"),
            (False, "deprecated"),
            (True, "stable"),
            (True, "deprecated"),
        ]
        # Kept within a limit applied in SQL too.
        (row,) = query_catalog(search_term="widget calibration", limit=1)
        assert row["status"] == "stable"
