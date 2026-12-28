"""The review queue (kyo_mcp/review.py), `kyo-cli review`, and the
review_queue prompt."""

import json

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.cli import run
from kyo_mcp.review import review_queue


def save(node_id, title, concept_type="concept", **fields):
    return store.save_concept(
        {"id": node_id, "type": concept_type, "title": title, **fields},
        f"# {title}\n",
        create=True,
    )


def ids(queue):
    return [e["id"] for e in queue]


def test_queue_order_and_what_it_leaves_out():
    save("kyo-plain", "Plain")
    save("kyo-linked", "Linked")
    save("kyo-rule", "A rule", concept_type="feedback")
    save("kyo-everywhere", "Everywhere", tags=["global"])
    save("kyo-user", "About the user", concept_type="user")
    save("kyo-old", "Old", status="deprecated")
    save("kyo-ok", "Reviewed")
    save("kyo-changed", "Changed")
    store.add_link("kyo-plain", "kyo-linked", "references")
    store.verify_concept("kyo-ok", {"by": "alice", "at": "2999-01-01T00:00:00Z"})
    # Reviewed, then changed: the review predates the content.
    store.verify_concept("kyo-changed", {"by": "alice", "at": "2000-01-01T00:00:00Z"})
    store.update_concept(
        "kyo-changed",
        {"generated": {"by": "test", "at": "2026-01-01T00:00:00Z"}},
    )

    queue = review_queue()
    assert ids(queue) == [
        "kyo-changed",
        "kyo-user",
        "kyo-everywhere",
        "kyo-rule",
        "kyo-linked",
        "kyo-plain",
    ]
    assert queue[0]["reason"] == "changed"
    assert queue[1]["reason"] == "unreviewed"
    assert queue[4]["inbound"] == 1
    assert [e["global"] for e in queue[:4]] == [False, True, True, False]


async def cli(capsys, *argv):
    code = await run(list(argv))
    out, err = capsys.readouterr()
    return code, json.loads(out) if out else None, err


@pytest.mark.asyncio
async def test_review_list(capsys):
    save("kyo-a", "A")
    save("kyo-b", "B", concept_type="decision")
    code, out, _ = await cli(capsys, "review", "--list", "--limit", "1")
    assert code == 0 and out["total"] == 2
    assert ids(out["queue"]) == ["kyo-b"]


@pytest.mark.asyncio
async def test_review_needs_a_terminal(capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    code, _, err = await cli(capsys, "review")
    assert code == 1 and "--list" in err


@pytest.mark.asyncio
async def test_review_records_only_what_the_reviewer_confirms(capsys, monkeypatch):
    save("kyo-1", "First", concept_type="feedback")
    save("kyo-2", "Second")
    save("kyo-3", "Third")
    answers = iter(["f", "y", "s", "q"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda: next(answers))

    code, out, err = await cli(capsys, "review", "--by", "alice")

    assert code == 0
    assert out == {
        "reviewed": ["kyo-1"],
        "skipped": ["kyo-2"],
        "by": "human:alice",
        "remaining": 2,
    }
    assert "[1/3] First" in err and "x-kyo-id: kyo-1" in err
    assert db.get_concept_by_id("kyo-1")["verified"][0]["by"] == "human:alice"
    assert not db.get_concept_by_id("kyo-2").get("verified")
    assert not db.get_concept_by_id("kyo-3").get("verified")
    assert ids(review_queue()) == ["kyo-2", "kyo-3"]


@pytest.mark.asyncio
async def test_review_stops_at_end_of_input(capsys, monkeypatch):
    save("kyo-1", "First")

    def eof():
        raise EOFError

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", eof)
    code, out, _ = await cli(capsys, "review", "--by", "alice")
    assert code == 0 and out["reviewed"] == [] and out["remaining"] == 1


@pytest.mark.asyncio
async def test_review_queue_prompt():
    from kyo_mcp.mcp_server import mcp

    save("kyo-rule", "A rule", concept_type="feedback")
    save("kyo-note", "A note")
    result = await mcp.get_prompt("review_queue", {"count": 1})
    text = result.messages[0].content.text
    assert "2 current concept(s) wait for a review; these 1 come first" in text
    assert "feedback/a-rule (feedback, never reviewed, 0 link(s) in): A rule" in text
    assert "A note" not in text
    assert "verify_kyo_node" in text and "kyo-cli verify_concept" in text


@pytest.mark.asyncio
async def test_review_queue_prompt_when_all_reviewed():
    from kyo_mcp.mcp_server import mcp

    save("kyo-ok", "Fine")
    store.verify_concept("kyo-ok", {"by": "alice", "at": "2999-01-01T00:00:00Z"})
    result = await mcp.get_prompt("review_queue")
    assert "nothing to review" in result.messages[0].content.text


def test_review_diff_follows_move_and_ignores_metadata():
    from kyo_mcp import history
    from kyo_mcp.review import review_diff

    history.init(store.history_repository(), store.bundle_dir())
    save("a", "Before")
    store.verify_concept("a", {"by": "reviewer", "at": "2026-01-01"})
    store.move_concept("a", "other/place")
    store.update_concept("a", {"title": "After", "tags": ["metadata-only"]}, "New body")
    save("b", "Linked")
    store.add_link("a", "b", "references")
    diff = review_diff(db.get_concept_by_id("a"))
    assert "-title: Before" in diff and "+title: After" in diff
    assert "-# Before" in diff and "+New body" in diff
    assert "metadata-only" not in diff and "Linked" not in diff


async def test_review_diff_fallback_shows_full_text(capsys, monkeypatch):
    save(
        "a",
        "Item",
        verified=[{"by": "human:test", "at": "2020-01-01"}],
        generated={"by": "example", "at": "2021-01-01"},
    )
    store.update_concept("a", {}, "line\n" * 100 + "LAST")
    answers = iter(["d", "q"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda: next(answers))
    code, _, err = await cli(capsys, "review", "--by", "test")
    assert code == 0 and "no content fingerprint" in err and "LAST" in err
