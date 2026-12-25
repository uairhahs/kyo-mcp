"""Catching up: `history log --since DATE --tag TAG` (kyo_mcp/changes.py)."""

import json
import shutil

import pytest
from kyo_mcp import history, store
from kyo_mcp.changes import changes_since
from kyo_mcp.cli import run

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def add(node_id, title, body="Body.\n", **fields):
    concept = {"id": node_id, "type": "t", "title": title, **fields}
    return store.save_concept(concept, body, create=True)


def start():
    history.init(store.history_repository(), store.bundle_dir())


@pytest.fixture
def clock(monkeypatch):
    """Commits are made on the day it is set to, at noon UTC."""
    real = history.git

    def on(day: str) -> None:
        def git(*args, env=None, **options):
            when = {"GIT_COMMITTER_DATE": f"{day}T12:00:00Z"}
            return real(*args, env={**(env or {}), **when}, **options)

        monkeypatch.setattr(history, "git", git)

    return on


def by_id(**options):
    return {c["id"]: c for c in changes_since(**options)["concepts"]}


def test_a_move_two_edits_and_a_deletion_are_one_concept():
    add("a", "Old name", tags=["acme"])
    add("b", "Bystander", tags=["other"])
    start()
    store.move_concept("a", "x/a")
    store.update_concept("a", {"title": "New name"})
    store.update_concept("a", {}, "Second.\n")
    store.delete_concept("a")
    store.update_concept("b", {}, "Changed.\n")
    result = changes_since(tags=["acme"])
    assert result["total"] == 1
    (entry,) = result["concepts"]
    assert entry["id"] == "a" and len(entry["commits"]) == 4
    assert entry["title"] == "New name" and entry["previous_title"] == "Old name"
    assert entry["path"] == "x/a" and entry["previous_path"] == "t/old-name"
    assert entry["changes"] == ["renamed", "moved", "edited", "deleted"]
    assert set(by_id()) == {"a", "b"}


def test_each_kind_of_change_is_the_net_result():
    for name in ("edited", "undone", "retired", "back", "tagged", "same"):
        status = "deprecated" if name == "back" else "stable"
        add(name, name, status=status, tags=["was"])
    start()
    add("made", "Made")
    store.update_concept("made", {}, "More.\n")
    add("brief", "Brief")
    store.delete_concept("brief")
    store.update_concept("edited", {}, "New.\n")
    store.update_concept("undone", {}, "New.\n")
    store.update_concept("undone", {}, "Body.\n")
    store.update_concept("retired", {"status": "deprecated"})
    store.update_concept("back", {"status": "stable"})
    store.update_concept("tagged", {"tags": ["now"]})
    assert {i: c["changes"] for i, c in by_id().items()} == {
        "made": ["created"],
        "brief": ["created", "deleted"],
        "edited": ["edited"],
        "undone": ["details"],
        "retired": ["retired"],
        "back": ["reinstated"],
        "tagged": ["details"],
    }
    assert set(by_id(tags=["now"])) == {"tagged"}
    assert "tagged" in by_id(tags=["was"])
    assert set(by_id(tags=["was", "now"])) == {"tagged"}
    limited = changes_since(limit=2)
    assert limited["total"] == 7
    assert [c["id"] for c in limited["concepts"]] == ["tagged", "back"]


def test_since_leaves_out_what_came_before(clock):
    clock("2026-03-01")
    add("a", "First")
    start()
    clock("2026-03-05")
    store.update_concept("a", {"title": "Second"})
    clock("2026-03-10")
    store.update_concept("a", {"title": "Third"})
    (entry,) = changes_since("2026-03-08")["concepts"]
    assert entry["previous_title"] == "Second" and len(entry["commits"]) == 1
    assert entry["last_change"].startswith("2026-03-10")
    assert changes_since("2026-03-10T12:00:01Z")["total"] == 0
    assert changes_since("2026-03-10T12:00:00Z")["total"] == 1
    assert "note" not in changes_since("2026-03-02")
    early = changes_since("2026-01-01")
    assert "only starts at 2026-03-01" in early["note"]
    assert by_id(since="2026-01-01")["a"]["changes"] == ["renamed"]


def test_a_half_written_draft_is_not_a_new_concept(clock):
    clock("2026-03-01")
    add("a", "A")
    start()
    file = store.concept_file("t/a")
    good = file.read_bytes()
    clock("2026-03-02")
    file.write_text("---\ntype: [oops\n---\n", encoding="utf-8")
    history.commit(store.history_repository(), store.bundle_dir())
    clock("2026-03-03")
    file.write_bytes(good.replace(b"Body.", "Bödy.".encode()))
    store.refresh()
    entry = by_id(since="2026-03-03")["a"]
    assert "created" not in entry["changes"] and "deleted" not in entry["changes"]
    assert by_id()["a"]["changes"] == ["edited"]


def test_a_reused_path_keeps_the_two_concepts_apart():
    add("a", "Same", tags=["old"])
    start()
    store.move_concept("a", "x/a")
    add("b", "Same")
    assert store.concept_file("t/same").is_file()
    found = by_id()
    assert found["a"]["changes"] == ["moved"]
    assert found["b"]["changes"] == ["created"]


async def test_cli(capsys):
    async def cli(*argv):
        code = await run(["history", *argv])
        out, err = capsys.readouterr()
        return code, json.loads(out or err)

    add("a", "A", tags=["acme"])
    assert "history init" in (await cli("log", "--since", "2026-01-01"))[1]["error"]
    start()
    store.update_concept("a", {}, "New.\n")
    code, out = await cli("log", "--since", "2026-01-01", "--tag", "acme")
    assert code == 0 and out["concepts"][0]["changes"] == ["edited"]
    code, plain = await cli("log")
    assert code == 0 and plain[0]["message"] == "Update A (a)"
    code, out = await cli("log", "--since", "yesterday")
    assert code == 1 and "is not a date" in out["error"]
    code, out = await cli("init", "--since", "2026-01-01")
    assert code == 1 and "history log" in out["error"]
