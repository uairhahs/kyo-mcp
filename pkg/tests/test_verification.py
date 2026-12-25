"""Human verification needs a human: the MCP tool asks the user to confirm
(elicitation), and the CLI is the way in for clients that can't ask."""

import json

import pytest
from kyo_mcp import store
from kyo_mcp.cli import run as cli_run
from kyo_mcp.database import get_concept_by_id
from kyo_mcp.mcp_server import mcp
from kyo_mcp.okf_schema import trust_tier
from mcp import types
from mcp.client import Client


@pytest.fixture(autouse=True)
def node():
    store.save_concept(
        {"id": "kyo-a", "type": "concept", "title": "Router", "description": "d"},
        "# Router\n",
        create=True,
    )


def _answer(action, **content):
    async def callback(context, params):
        callback.message = params.message
        return types.ElicitResult(action=action, content=content or None)

    return callback


def _verified_by():
    return [v["by"] for v in get_concept_by_id("kyo-a").get("verified") or []]


async def _verify(**client_kwargs):
    async with Client(mcp, **client_kwargs) as client:
        return await client.call_tool("verify_kyo_node", {"node_id": "kyo-a"})


def _text(result):
    return " ".join(c.text for c in result.content if hasattr(c, "text"))


@pytest.mark.asyncio
async def test_the_agent_cannot_name_the_reviewer():
    async with Client(mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    schema = tools["verify_kyo_node"].input_schema
    assert set(schema["properties"]) == {"node_id"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_user_confirms_and_names_the_reviewer(mode):
    # auto: the 2026-07-28 input-required round trip; legacy: a
    # server-to-client elicitation request in the middle of the call.
    callback = _answer("accept", reviewed=True, reviewer="alice")
    result = await _verify(elicitation_callback=callback, mode=mode)
    assert not result.is_error, _text(result)
    assert "Router" in callback.message
    assert _verified_by() == ["human:alice"]
    assert trust_tier(get_concept_by_id("kyo-a")["verified"]) == "Human-Reviewed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "callback",
    [
        _answer("decline"),
        _answer("cancel"),
        _answer("accept", reviewed=False, reviewer="alice"),
        _answer("accept", reviewed=True, reviewer="  "),
    ],
)
async def test_anything_but_a_named_confirmation_verifies_nothing(callback):
    result = await _verify(elicitation_callback=callback)
    assert result.is_error
    assert _verified_by() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_client_without_elicitation_points_to_the_cli(mode):
    result = await _verify(mode=mode)
    assert result.is_error
    assert "kyo-cli verify_concept kyo-a" in _text(result)
    assert _verified_by() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_missing_node_fails_without_prompting(mode):
    called = False

    async def callback(context, params):
        nonlocal called
        called = True
        return types.ElicitResult(
            action="accept", content={"reviewed": True, "reviewer": "alice"}
        )

    async with Client(mcp, elicitation_callback=callback, mode=mode) as client:
        result = await client.call_tool("verify_kyo_node", {"node_id": "kyo-missing"})
    assert result.is_error
    assert "not found" in _text(result)
    assert called is False


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_externally_added_file_shows_title_in_prompt(mode):
    file = store.bundle_dir() / "concept" / "external.md"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        "---\ntype: concept\ntitle: External Guide\nx-kyo-id: kyo-ext\n---\nBody\n",
        encoding="utf-8",
    )
    callback = _answer("accept", reviewed=True, reviewer="alice")
    async with Client(mcp, elicitation_callback=callback, mode=mode) as client:
        result = await client.call_tool("verify_kyo_node", {"node_id": "kyo-ext"})
    assert not result.is_error, _text(result)
    assert "External Guide" in callback.message


@pytest.mark.asyncio
async def test_cli_verify_concept(capsys, monkeypatch):
    assert await cli_run(["verify_concept", "kyo-a", "--by", "human:bob"]) == 0
    assert json.loads(capsys.readouterr().out)["by"] == "human:bob"
    assert _verified_by() == ["human:bob"]

    monkeypatch.setattr("getpass.getuser", lambda: "carol")
    assert await cli_run(["verify_concept", "kyo-a"]) == 0
    assert _verified_by() == ["human:bob", "human:carol"]

    assert await cli_run(["verify_concept", "kyo-missing"]) == 1
    assert "not found" in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_review_does_not_follow_an_edit(mode):
    calls = 0

    async def callback(context, params):
        nonlocal calls
        calls += 1
        if calls > 1:
            return types.ElicitResult(action="decline")
        store.update_concept("kyo-a", {}, "Changed")
        return types.ElicitResult(
            action="accept", content={"reviewed": True, "reviewer": "alice"}
        )

    result = await _verify(elicitation_callback=callback, mode=mode)
    assert result.is_error
    assert not _verified_by()


def test_review_tracks_content_across_direct_edits():
    from kyo_mcp.review import review_queue

    store.verify_concept("kyo-a", {"by": "test", "at": "2026-01-01"})
    store.update_concept("kyo-a", {"tags": ["new"]})
    assert not review_queue()
    file = store.concept_file(get_concept_by_id("kyo-a")["bundle_path"])
    file.write_text(file.read_text() + "Changed")
    store.refresh()
    assert review_queue()[0]["reason"] == "changed"
