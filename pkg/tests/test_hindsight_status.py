"""A node's status travels to Hindsight, so recall can leave out knowledge
that is no longer current (OKF §5.4), as search_knowledge's current_only
does locally (kyo_mcp/bridge.py)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import tests.hindsight_fixtures as hindsight
from kyo_mcp import store
from kyo_mcp.bridge import (
    NOT_CURRENT_TAG,
    BridgeLayer,
    _content_hash,
    hindsight_content,
    hindsight_tags,
)
from kyo_mcp.database import get_concept_by_id, set_sync_hash
from kyo_mcp.okf_schema import OKFConcept, is_current_status


def _concept(**extra) -> OKFConcept:
    return OKFConcept(
        id="kyo-a",
        type="concept",
        title="Router",
        description="Home router",
        tags=["net"],
        **extra,
    )


def _response(status, payload=None):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload or {}
    response.text = ""
    return response


class TestCurrentStatus:
    @pytest.mark.parametrize("status", [None, "", "stable", "draft"])
    def test_current(self, status):
        assert is_current_status(status)

    @pytest.mark.parametrize("status", ["deprecated", "retired", "archived"])
    def test_not_current(self, status):
        assert not is_current_status(status)


class TestContentAndTags:
    def test_stable_content_and_tags_are_unchanged(self):
        # Every stable node keeps the hash it was synced with, so adding
        # the status resubmits nothing that is still current.
        concept = _concept()
        assert hindsight_content(concept, None) == "Router: Home router\nTags: net"
        assert hindsight_tags(concept) == ["net"]

    def test_deprecated_node_says_so_and_is_tagged(self):
        concept = _concept(status="deprecated", superseded_by="/concept/new.md")
        content = hindsight_content(concept, None)
        assert content == (
            "Router: Home router\nTags: net\n"
            "Status: deprecated\nSuperseded by: /concept/new.md"
        )
        assert hindsight_tags(concept) == ["net", NOT_CURRENT_TAG]

    def test_unknown_status_is_not_current(self):
        concept = _concept(status="retired")
        assert "Status: retired" in hindsight_content(concept, None)
        assert NOT_CURRENT_TAG in hindsight_tags(concept)

    def test_draft_is_current_but_still_says_so(self):
        concept = _concept(status="draft")
        assert "Status: draft" in hindsight_content(concept, None)
        assert NOT_CURRENT_TAG not in hindsight_tags(concept)

    def test_tags_are_not_mutated(self):
        concept = _concept(status="deprecated")
        hindsight_tags(concept)
        assert concept.tags == ["net"]


class TestSync:
    @pytest.mark.asyncio
    async def test_deprecating_a_synced_node_resubmits_it_tagged(self):
        store.save_concept(
            {
                "id": "kyo-a",
                "type": "concept",
                "title": "Router",
                "description": "Home router",
            },
            None,
            create=True,
        )
        concept = OKFConcept.model_validate(get_concept_by_id("kyo-a"))
        set_sync_hash(
            "kyo-a", "hindsight", _content_hash(hindsight_content(concept, None))
        )

        retained = []

        def fake(method, url, **kwargs):
            if method == "GET":
                return _response(404)
            retained.append(kwargs["json"]["items"][0])
            return _response(
                200, hindsight.retain_response(kwargs["json"]["operation_id"])
            )

        with patch("httpx.AsyncClient.request", new=AsyncMock(side_effect=fake)):
            assert await BridgeLayer().sync_concept_to_hindsight(concept)
            assert retained == []  # stable and unchanged: skipped

            store.update_concept("kyo-a", {"status": "deprecated"})
            concept = OKFConcept.model_validate(get_concept_by_id("kyo-a"))
            assert await BridgeLayer().sync_concept_to_hindsight(concept)

        assert len(retained) == 1
        assert NOT_CURRENT_TAG in retained[0]["tags"]
        assert "Status: deprecated" in retained[0]["content"]


class TestRecall:
    @pytest.mark.asyncio
    async def test_recall_leaves_out_not_current_by_default(self):
        with patch(
            "httpx.AsyncClient.request",
            new_callable=AsyncMock,
            return_value=_response(200, hindsight.recall_response([])),
        ) as request:
            await BridgeLayer().recall_from_hindsight("router")
        sent = request.call_args.kwargs["json"]
        assert sent["tag_groups"] == [
            {"not": {"tags": [NOT_CURRENT_TAG], "match": "any_strict"}}
        ]

    @pytest.mark.asyncio
    async def test_recall_can_include_not_current(self):
        with patch(
            "httpx.AsyncClient.request",
            new_callable=AsyncMock,
            return_value=_response(200, hindsight.recall_response([])),
        ) as request:
            await BridgeLayer().recall_from_hindsight("router", current_only=False)
        assert "tag_groups" not in request.call_args.kwargs["json"]

    @pytest.mark.asyncio
    async def test_materialize_does_not_copy_kyo_tags(self):
        with patch(
            "httpx.AsyncClient.request",
            new_callable=AsyncMock,
            return_value=_response(
                200,
                hindsight.recall_response(
                    [
                        hindsight.recall_result(
                            id="mem-r",
                            text="The router hands out addresses",
                            tags=["net", NOT_CURRENT_TAG],
                        )
                    ]
                ),
            ),
        ):
            stats = await BridgeLayer().materialize_from_hindsight("router")
        assert stats["created"] == 1
        created = get_concept_by_id("kyo-recall-mem-r")
        assert created["tags"] == ["net", "source:hindsight-recall"]
