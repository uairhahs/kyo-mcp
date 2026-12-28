"""Why a search returned what it did: `--explain` and `explain`."""

import json

from kyo_mcp import store
from kyo_mcp.cli import run
from kyo_mcp.mcp_server import search_knowledge


def save(node_id, title, body="Nothing here.\n", **fields):
    store.save_concept(
        {"id": node_id, "type": "concept", "title": title, **fields}, body, create=True
    )


async def search(capsys, *argv):
    assert await run(["search_concepts", *argv]) == 0
    return json.loads(capsys.readouterr().out)


async def test_explain_names_fields_and_missing_words(capsys):
    save("full", "Rotating keys", "Use the yubikey.\n", tags=["security"])
    save("some", "Key cabinet", description="Where keys hang")
    plain = await search(capsys, "the", "key", "yubikey", "security")
    rows = await search(capsys, "the", "key", "yubikey", "security", "--explain")
    assert [r["id"] for r in rows] == [r["id"] for r in plain] == ["full", "some"]
    assert rows[0].pop("explain") == {
        "match": "all words",
        "fields": {"title": ["key"], "tags": ["security"], "body": ["yubikey"]},
        "unmatched": [],
    }
    assert rows[1].pop("explain") == {
        "match": "some words",
        "fields": {"title": ["key"], "description": ["key"]},
        "unmatched": ["yubikey", "security"],
    }
    assert rows == plain

    text = await search_knowledge("key yubikey", explain=True)
    assert "Why: all words: title (key), body (yubikey)\n" in text
    assert "Why: some words: title (key), description (key); not found: yubikey" in text
    assert "Why:" not in await search_knowledge("key yubikey")


async def test_explain_says_which_old_name_led_to_the_successor(capsys):
    save("new", "Forgejo")
    save("old", "Gitea", status="deprecated", superseded_by="/concept/forgejo.md")
    (row,) = await search(capsys, "gitea", "--current-only", "--explain")
    assert row["id"] == "new" and row["replaces"] == {"id": "old", "title": "Gitea"}
    assert row["explain"]["fields"] == {"title": ["gitea"]}
    text = await search_knowledge("gitea", current_only=True, explain=True)
    assert "matched as **Gitea** (`concept/gitea`), which it replaces" in text
    (plain,) = await search(capsys, "gitea", "--current-only")
    assert "replaces" not in plain and "explain" not in plain


async def test_explain_without_words_or_results(capsys):
    save("a", "Alpha")
    (row,) = await search(capsys, "--explain")
    assert row["explain"]["match"] == "filters only"
    assert await search(capsys, "zebra", "--explain") == []
    await search(capsys, '"quote"', "-", "AND", "(", "title:", "--explain")
