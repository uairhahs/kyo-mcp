"""Moving a concept's file rewrites every reference to it (store.move_concept)."""

import sys

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.bundle_format import rewrite_body_links
from kyo_mcp.review import review_queue


def save(node_id, title, body=None, concept_type="concept", **fields):
    return store.save_concept(
        {"id": node_id, "type": concept_type, "title": title, **fields},
        body if body is not None else f"# {title}\n",
        create=True,
    )


def path_of(node_id):
    return db.get_concept_by_id(node_id)["bundle_path"]


def text_of(node_id):
    return store.concept_file(path_of(node_id)).read_text()


def linked(source_id):
    return {
        (link["target_id"], link["relation_type"])
        for link in db.get_links(source_id, direction="out")
    }


def test_retitled_concept_moves_and_inbound_references_follow():
    save("kyo-t", "Old Title")
    assert path_of("kyo-t") == "concept/old-title"
    save(
        "kyo-a",
        "Absolute",
        "See [it](/concept/old-title.md#why) and `[code](/concept/old-title.md)`.\n",
    )
    save("kyo-r", "Relative", "See [it](./old-title.md).\n")
    save(
        "kyo-d",
        "Deprecated",
        status="deprecated",
        superseded_by="/concept/old-title.md",
    )
    store.add_link("kyo-a", "kyo-t", "depends_on")
    store.update_concept("kyo-t", {"title": "New Title", "type": "decision"})
    assert path_of("kyo-t") == "concept/old-title"  # a retitle alone doesn't move

    result = store.move_concept("kyo-t")

    assert result["from"] == "concept/old-title"
    assert result["to"] == "decision/new-title"
    assert sorted(result["updated"]) == ["kyo-a", "kyo-d", "kyo-r"]
    assert path_of("kyo-t") == "decision/new-title"
    assert not (store.bundle_dir() / "concept" / "old-title.md").exists()
    assert "x-kyo-id: kyo-t" in text_of("kyo-t")

    absolute = text_of("kyo-a")
    assert "[it](/decision/new-title.md#why)" in absolute  # form and fragment kept
    assert "`[code](/concept/old-title.md)`" in absolute  # code is left alone
    assert "target: /decision/new-title.md" in absolute  # x-kyo-links
    assert "[it](../decision/new-title.md)" in text_of("kyo-r")
    assert "superseded_by: /decision/new-title.md" in text_of("kyo-d")

    assert ("kyo-t", "depends_on") in linked("kyo-a")
    assert ("kyo-t", "references") in linked("kyo-r")
    assert ("kyo-t", "superseded_by") in linked("kyo-d")

    # Nothing is left for a refresh to find out of step.
    store.refresh()
    assert path_of("kyo-t") == "decision/new-title"
    assert ("kyo-t", "references") in linked("kyo-r")


def test_moved_files_own_relative_links_follow_it():
    save("kyo-n", "Neighbour")
    save(
        "kyo-m",
        "Mover",
        "Next to [n](./neighbour.md), and [web](https://example.com/a.md).\n",
    )
    store.add_link("kyo-m", "kyo-n", "relates_to")

    store.move_concept("kyo-m", "archive/2026/mover")

    moved = text_of("kyo-m")
    assert "[n](../../concept/neighbour.md)" in moved
    assert "[web](https://example.com/a.md)" in moved
    assert linked("kyo-m") >= {("kyo-n", "references"), ("kyo-n", "relates_to")}


def test_move_to_an_explicit_path_and_back():
    save("kyo-x", "X")
    save("kyo-y", "Y", "Uses [x](/concept/x.md).\n")
    assert store.move_concept("kyo-x", "/notes/x.md")["to"] == "notes/x"
    assert "[x](/notes/x.md)" in text_of("kyo-y")
    store.move_concept("kyo-x", "concept/x")
    assert "[x](/concept/x.md)" in text_of("kyo-y")
    assert not (store.bundle_dir() / "notes").exists()  # the emptied folder went


def test_move_refuses_a_taken_or_invalid_path():
    save("kyo-p", "P")
    save("kyo-q", "Q")
    with pytest.raises(ValueError, match="already taken"):
        store.move_concept("kyo-p", "concept/q")
    with pytest.raises(ValueError, match="not a valid"):
        store.move_concept("kyo-p", "../outside")
    with pytest.raises(KeyError):
        store.move_concept("kyo-nope")
    assert path_of("kyo-p") == "concept/p"


def test_move_to_where_it_already_is_changes_nothing():
    save("kyo-s", "Stays")
    before = text_of("kyo-s")
    assert store.move_concept("kyo-s") == {
        "from": "concept/stays",
        "to": "concept/stays",
        "updated": [],
        "skipped": [],
    }
    assert text_of("kyo-s") == before


def test_suggested_path_taken_by_another_gets_a_variant():
    save("kyo-1", "Same", concept_type="lesson")
    save("kyo-2", "Other")
    store.update_concept("kyo-2", {"title": "Same", "type": "lesson"})
    result = store.move_concept("kyo-2")
    assert result["to"].startswith("lesson/same-")
    assert path_of("kyo-1") == "lesson/same"


@pytest.mark.parametrize(
    "body, expected",
    [
        ("[a](/old.md)", "[a](/new/place.md)"),
        ("[a](old.md 'title')", "[a](./new/place.md 'title')"),
        ("[a](./other.md)", "[a](./other.md)"),
        ("```\n[a](/old.md)\n```", "```\n[a](/old.md)\n```"),
        ("![img](/old.md)", "![img](/old.md)"),
    ],
)
def test_rewrite_body_links(body, expected):
    def remap(path):
        return "new/place" if path == "old" else path

    assert rewrite_body_links(body, "here", "here", remap) == expected


def test_a_case_only_move_is_refused_or_skipped():
    # On a case-insensitive file system the two names are one file: writing
    # the new one and deleting the old would delete the concept.
    save("kyo-c", "Mixed", bundle_path="Concept/Mixed")
    assert path_of("kyo-c") == "Concept/Mixed"
    assert store.move_concept("kyo-c")["to"] == "Concept/Mixed"  # suggested: same file
    with pytest.raises(ValueError, match="only in letter case"):
        store.move_concept("kyo-c", "concept/mixed")
    assert store.concept_file("Concept/Mixed").exists()


def test_unrelated_metadata_is_left_alone():
    save("kyo-a", "A")
    save("kyo-e", "E")
    file = store.concept_file(path_of("kyo-e"))
    file.write_text(
        file.read_text().replace(
            "status: stable\n", "status: stable\nexecutor:\n  name: ci\n"
        )
    )
    store.refresh()
    before = file.read_text()
    assert store.move_concept("kyo-a", "notes/a")["updated"] == []
    assert file.read_text() == before


def test_a_referrer_that_does_not_parse_is_skipped_not_overwritten():
    save("kyo-a", "A")
    save("kyo-b", "B", "See [a](/concept/a.md).\n")
    file = store.concept_file(path_of("kyo-b"))
    broken = file.read_text().replace("title: B", "title: [unclosed")
    file.write_text(broken)
    result = store.move_concept("kyo-a", "notes/a")
    assert result["skipped"] == ["kyo-b"] and result["updated"] == []
    assert file.read_text() == broken  # the edit in progress survives


def test_paths_with_spaces_stay_links():
    save("kyo-s", "Spaced", bundle_path="notes/My Note")
    save(
        "kyo-r", "Referrer", "See [s](./My%20Note.md).\n", bundle_path="notes/referrer"
    )
    store.move_concept("kyo-r", "archive/referrer")
    assert "[s](../notes/My%20Note.md)" in text_of("kyo-r")
    assert ("kyo-s", "references") in linked("kyo-r")
    with pytest.raises(ValueError, match="no spaces"):
        store.move_concept("kyo-s", "notes/Another Note")


def test_moved_files_attachments_follow_it():
    save(
        "kyo-m",
        "Mover",
        "[spec](./spec.pdf), ![d](../img/d.png), [web](https://x.test/a.pdf), [top](#top)\n",
    )
    store.move_concept("kyo-m", "archive/2026/mover")
    moved = text_of("kyo-m")
    assert "[spec](../../concept/spec.pdf)" in moved
    assert "![d](../../img/d.png)" in moved
    assert "[web](https://x.test/a.pdf)" in moved and "[top](#top)" in moved


@pytest.mark.parametrize("stop_after", [1, 2, 3, 4])
@pytest.mark.parametrize("tracked", [False, True])
def test_resume_move_after_each_change(stop_after, tracked, monkeypatch):
    from kyo_mcp import history

    save("a", "Alpha")
    for other in ("b", "c"):
        save(other, other, "[A](alpha.md)")
    if tracked:
        history.init(store.history_repository(), store.bundle_dir())
    count = 0

    def interrupt(fn):
        def wrapped(file, *args):
            nonlocal count
            fn(file, *args)
            if file.suffix == ".md":
                count += 1
                if count == stop_after:
                    raise OSError("interrupted")

        return wrapped

    with monkeypatch.context() as patch:
        for name in ("write_file", "remove_file"):
            patch.setattr(store, name, interrupt(getattr(store, name)))
        with pytest.raises(OSError, match="interrupted"):
            store.move_concept("a", "concept/new")
    db.close_connections()
    store.refresh()
    assert not store.move_journal().exists()
    assert path_of("a") == "concept/new"
    assert not store.concept_file("concept/alpha").exists()
    assert all("new.md" in text_of(i) for i in ("b", "c"))
    assert len(db.query_catalog()) == 3
    if tracked:
        assert len(history.log(store.history_repository(), store.bundle_dir())) == 2


def test_intervening_edit_pauses_move(monkeypatch):
    save("a", "Alpha")
    save("b", "Beta", "[A](alpha.md)")
    file = store.concept_file(path_of("b"))
    original = file.read_bytes()
    with monkeypatch.context() as patch:

        def stop(*args):
            raise OSError("stop")

        patch.setattr(store, "remove_file", stop)
        with pytest.raises(OSError):
            store.move_concept("a", "concept/new")
    file.write_bytes(b"outside edit")
    with pytest.raises(store.InterruptedMove):
        store.refresh()
    assert file.read_bytes() == b"outside edit"
    file.write_bytes(original)
    store.refresh()
    assert "new.md" in text_of("b")


def test_an_edit_while_the_move_is_worked_out_stops_it_cleanly(monkeypatch):
    save("a", "Alpha")
    for other in ("b", "c"):
        save(other, other, "[A](alpha.md)")
    file = store.concept_file(path_of("c"))
    edited = file.read_bytes() + b"\nJust typed.\n"
    untouched = text_of("b")
    real = store.begin_action

    def edit_then_begin(*args):
        real(*args)
        file.write_bytes(edited)

    with monkeypatch.context() as patch:
        patch.setattr(store, "begin_action", edit_then_begin)
        with pytest.raises(ValueError, match="differs from the index"):
            store.move_concept("a", "concept/new")
    assert file.read_bytes() == edited and text_of("b") == untouched
    assert_nothing_moved("concept/alpha")


def test_an_edit_during_the_writes_is_never_overwritten(monkeypatch):
    save("a", "Alpha")
    save("b", "Beta", "[A](alpha.md)")
    file = store.concept_file(path_of("b"))
    real = store.write_file

    def edit_after_first_write(target, content):
        real(target, content)
        if target.name == "new.md":
            file.write_bytes(b"outside edit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "write_file", edit_after_first_write)
        with pytest.raises(store.InterruptedMove):
            store.move_concept("a", "concept/new")
    assert file.read_bytes() == b"outside edit"


def assert_nothing_moved(path):
    assert not store.move_journal().exists()
    assert path_of("a") == path
    assert store.concept_file(path).exists()
    store.update_concept("a", {"title": "Still editable"})


def test_unwritable_destination_leaves_no_plan():
    save("a", "Alpha")
    blocker = store.bundle_dir() / "assets" / "spec.pdf"
    blocker.parent.mkdir()
    blocker.write_bytes(b"pdf")
    with pytest.raises(ValueError, match="is a file"):
        store.move_concept("a", "assets/spec.pdf/note")
    assert_nothing_moved("concept/alpha")


def test_failed_first_write_drops_the_plan(monkeypatch):
    save("a", "Alpha")
    real = store.write_file

    def full(file, content):
        if file.suffix == ".md":
            raise OSError("disk full")
        real(file, content)

    with monkeypatch.context() as patch:
        patch.setattr(store, "write_file", full)
        with pytest.raises(OSError, match="disk full"):
            store.move_concept("a", "concept/new")
    assert_nothing_moved("concept/alpha")


@pytest.mark.skipif(sys.platform == "win32", reason="links need privileges")
def test_symlinked_referrer_stops_the_move_before_the_plan():
    save("a", "Alpha")
    save("b", "Beta", "[A](alpha.md)")
    file = store.concept_file(path_of("b"))
    real = file.with_name("real.txt")
    file.rename(real)
    file.symlink_to(real.name)
    with pytest.raises(ValueError, match="symbolic link"):
        store.move_concept("a", "concept/new")
    assert file.is_symlink()
    assert_nothing_moved("concept/alpha")


def test_reviews_survive_rewritten_links_but_not_edits():
    save("a", "Alpha", "[B](beta.md)")
    save("b", "Beta", "[A](alpha.md)")
    save("c", "Gamma", "[A](alpha.md)")
    for node_id in "abc":
        store.verify_concept(node_id, {"by": "test", "at": "2026-01-01"})
    store.update_concept("c", {}, "Edited [A](alpha.md)")

    store.move_concept("a", "moved/new")

    assert "/new.md" in text_of("b") and "beta.md" in text_of("a")
    assert [r["id"] for r in review_queue()] == ["c"]
    store.update_concept("b", {}, "Edited")
    assert {r["id"] for r in review_queue()} == {"b", "c"}
