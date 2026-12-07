"""What Kyo retains in Hindsight: a concept's title, description and tags,
and its markdown body, where most of its facts are (kyo_mcp/bridge.py)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import tests.hindsight_fixtures as hindsight
from kyo_mcp import store
from kyo_mcp.bridge import BridgeLayer, _content_hash, hindsight_content
from kyo_mcp.bundle_format import LINKS_START
from kyo_mcp.database import get_concept_by_id, get_sync_hash, set_sync_hash
from kyo_mcp.okf_schema import OKFConcept

BODY = "# Router\n\nThe router runs firmware 2.1 and hands out addresses.\n"


def _response(status, payload=None):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload or {}
    response.text = ""
    return response


class _Hindsight:
    """Knows no operations or documents; records retained content."""

    def __init__(self):
        self.retained = []

    def __call__(self, method, url, **kwargs):
        if method == "GET":
            return _response(404)
        assert method == "POST" and url.endswith("/memories"), (method, url)
        item = kwargs["json"]["items"][0]
        self.retained.append(item["content"])
        return _response(200, hindsight.retain_response(kwargs["json"]["operation_id"]))


def _hindsight():
    fake = _Hindsight()
    return fake, patch("httpx.AsyncClient.request", new=AsyncMock(side_effect=fake))


def _save(node_id, body, **extra):
    store.save_concept(
        {
            "id": node_id,
            "type": "concept",
            "title": "Router",
            "description": "Home router",
            **extra,
        },
        body,
        create=True,
    )
    return OKFConcept.model_validate(get_concept_by_id(node_id))


class TestContent:
    def test_body_follows_the_summary(self):
        concept = OKFConcept(
            id="kyo-a",
            type="concept",
            title="Router",
            description="Home router",
            tags=["net"],
        )
        assert hindsight_content(concept, BODY) == (
            "Router: Home router\nTags: net\n\n" + BODY.strip()
        )

    def test_default_body_is_left_out(self):
        # Unchanged content for nodes without a body of their own, so their
        # recorded sync hashes still match and they aren't resubmitted.
        concept = OKFConcept(
            id="kyo-a", type="concept", title="Router", description="Home router"
        )
        assert (
            hindsight_content(concept, concept.default_body()) == "Router: Home router"
        )
        assert hindsight_content(concept, None) == "Router: Home router"
        assert hindsight_content(concept, "  \n") == "Router: Home router"

    def test_generated_links_section_is_not_sent(self):
        concept = OKFConcept(
            id="kyo-a", type="concept", title="Router", description="Home router"
        )
        body = BODY + f"\n{LINKS_START}\n## Links\n\n- x\n<!-- /kyo:links -->\n"
        content = hindsight_content(concept, body)
        assert LINKS_START not in content and "## Links" not in content


class TestSync:
    @pytest.mark.asyncio
    async def test_sync_sends_the_body_from_the_catalogue(self):
        concept = _save("kyo-a", BODY)
        fake, patched = _hindsight()
        with patched:
            assert await BridgeLayer().sync_concept_to_hindsight(concept)
        assert "firmware 2.1" in fake.retained[0]

    @pytest.mark.asyncio
    async def test_body_only_edit_is_resynced(self):
        concept = _save("kyo-a", BODY)
        set_sync_hash(
            "kyo-a", "hindsight", _content_hash(hindsight_content(concept, BODY))
        )
        fake, patched = _hindsight()
        with patched:
            assert await BridgeLayer().sync_concept_to_hindsight(concept)
        assert fake.retained == []  # unchanged: skipped

        store.update_concept("kyo-a", {}, body=BODY.replace("2.1", "3.0"))
        concept = OKFConcept.model_validate(get_concept_by_id("kyo-a"))
        with patched:
            assert await BridgeLayer().sync_concept_to_hindsight(concept)
        assert len(fake.retained) == 1 and "3.0" in fake.retained[0]

    @pytest.mark.asyncio
    async def test_default_body_node_keeps_its_recorded_hash(self):
        concept = _save("kyo-a", "")  # gets the default body
        set_sync_hash("kyo-a", "hindsight", _content_hash("Router: Home router"))
        fake, patched = _hindsight()
        with patched:
            assert await BridgeLayer().sync_concept_to_hindsight(concept)
        assert fake.retained == []

    @pytest.mark.asyncio
    async def test_sync_all_sends_each_body(self):
        _save("kyo-a", BODY)
        store.save_concept(
            {
                "id": "kyo-b",
                "type": "concept",
                "title": "NAS",
                "description": "Storage",
            },
            "# NAS\n\nZFS mirror of two 8 TB disks.\n",
            create=True,
        )
        fake, patched = _hindsight()
        bridge = BridgeLayer()
        with patched, patch.object(
            bridge, "sync_concept_to_mnemosyne", new=AsyncMock(return_value=True)
        ):
            stats = await bridge.sync_all_concepts()
        assert stats["hindsight_success"] == 2
        assert sorted("firmware" in c or "ZFS mirror" in c for c in fake.retained) == [
            True,
            True,
        ]
        assert get_sync_hash("kyo-a", "hindsight") is None  # recorded on completion
