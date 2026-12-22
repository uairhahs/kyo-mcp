"""Merging two devices' copies of a bundle (kyo_mcp/merge.py)."""

import datetime
import random
import re

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.lint import lint_catalogue
from kyo_mcp.merge import merge_bundles
from kyo_mcp.okf_schema import GeneratedInfo, OKFConcept, render_document, trust_tier

NOW = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
OLD, MID, NEW = (f"2026-0{m}-01T00:00:00Z" for m in (1, 2, 3))


def note(body="Body.\n", at=OLD, node_id="kyo-a", **fields):
    front = {
        "type": "t",
        "title": "A",
        "status": "stable",
        "generated": {"by": "x/1", "at": at},
        "x-kyo-id": node_id,
        **fields,
    }
    front = {k: v for k, v in front.items() if v is not None}
    return render_document(front, body).encode()


def merge(base, ours, theirs):
    """Merge, checking that the answer doesn't depend on whose copy is whose."""
    result = merge_bundles(base, ours, theirs, NOW)
    swapped = merge_bundles(base, theirs, ours, NOW)
    assert result == swapped
    return result


def merge_one(base, ours, theirs):
    result = merge(*({"t/a.md": v} if v else {} for v in (base, ours, theirs)))
    assert list(result.files) == ["t/a.md"]
    concept, body = OKFConcept.from_markdown(result.files["t/a.md"].decode())
    return concept, body, concept.metadata.get("x-kyo-conflicts") or []


def test_one_side_changed_keeps_its_bytes():
    base = {"t/a.md": note(), "t/b.md": note(node_id="kyo-b")}
    # Not how Kyo would write it: a merge mustn't reformat what it only copies.
    by_hand = b"---\ntype:   t\ntitle: 'A'\nx-kyo-id: kyo-a\n---\nMine.\r\n"
    ours = {**base, "t/a.md": by_hand}
    theirs = {**base, "t/c.md": note(node_id="kyo-c")}
    result = merge(base, ours, theirs)
    assert result.files == {**ours, **theirs, "t/a.md": by_hand}
    assert not (result.conflicted or result.restored or result.renamed)


def test_both_add_and_remove_list_items():
    base = note(tags=["x", "y"], sources=[{"resource": "https://a.test"}])
    ours = note(tags=["y", "mine"], sources=[{"resource": "https://a.test"}])
    theirs = note(
        tags=["x", "y", "yours"],
        sources=[{"resource": "https://a.test"}, {"resource": "https://b.test"}],
    )
    concept, _, conflicts = merge_one(base, ours, theirs)
    assert set(concept.tags) == {"y", "mine", "yours"}
    assert [s.resource for s in concept.sources] == ["https://a.test", "https://b.test"]
    assert not conflicts


def test_different_fields_and_passages_merge_cleanly():
    base = note("One.\n\nTwo.\n\nThree.\n", description="D")
    ours = note("One, mine.\n\nTwo.\n\nThree.\n", MID, description="D")
    theirs = note("One.\n\nTwo.\n\nThree, yours.\n", NEW, description="E")
    concept, body, conflicts = merge_one(base, ours, theirs)
    assert body == "One, mine.\n\nTwo.\n\nThree, yours.\n"
    assert concept.description == "E" and not conflicts


@pytest.mark.parametrize(
    "mine, yours, expected",
    [
        ("\n## Mine\n", "\n## Yours\n", "Body.\n\n## Mine\n\n## Yours\n"),
        ("- mine\n", "- yours\n", "Body.\n- mine\n- yours\n"),
        ("\nMine.", "\nYours.", "Body.\n\nMine.\n\nYours.\n"),
    ],
)
def test_additions_at_the_same_place_are_both_kept(mine, yours, expected):
    base = note("Body.\n")
    ours, theirs = note(f"Body.\n{mine}", MID), note(f"Body.\n{yours}", NEW)
    _, body, conflicts = merge_one(base, ours, theirs)
    assert body == expected and not conflicts


def test_same_passage_keeps_the_newer_and_records_the_other():
    base = note("Intro.\n\nPort 80.\n", description="D")
    ours = note("Intro.\n\nPort 81.\n", NEW, description="Mine")
    theirs = note("Intro.\n\nPort 82.\n", MID, description="Yours")
    concept, body, conflicts = merge_one(base, ours, theirs)
    assert body == "Intro.\n\nPort 81.\n" and concept.description == "Mine"
    written = {"by": "x/1", "at": MID}
    assert conflicts == [
        {"field": "description", "kept": "Mine", "other": "Yours", "written": written},
        {
            "field": "body",
            "kept": "Port 81.\n",
            "other": "Port 82.\n",
            "written": written,
        },
    ]


def test_an_edit_wins_over_removing_the_passage():
    base = note("Keep.\n\nOld.\n\nEnd.\n")
    ours = note("Keep.\n\nEnd.\n", NEW)
    theirs = note("Keep.\n\nOld, but fixed.\n\nEnd.\n", MID)
    _, body, conflicts = merge_one(base, ours, theirs)
    assert "Old, but fixed." in body
    assert [c["field"] for c in conflicts] == ["body"]


def test_written_separately_on_both_devices():
    concept, body, conflicts = merge_one(
        None, note("Mine.\n", NEW, tags=["a"]), note("Yours.\n", MID, tags=["b"])
    )
    assert body == "Mine.\n" and set(concept.tags) == {"a", "b"}
    assert conflicts[0]["other"] == "Yours.\n"


def test_retiring_a_concept_is_one_decision():
    base = note()
    ours = note(status="deprecated", superseded_by="./b.md")
    theirs = note("Body.\n\nMore.\n", NEW)
    concept, body, conflicts = merge_one(base, ours, theirs)
    assert (concept.status, concept.superseded_by) == ("deprecated", "./b.md")
    assert "More." in body and not conflicts

    theirs = note(status="deprecated", superseded_by="./c.md", at=NEW)
    concept, _, conflicts = merge_one(base, ours, theirs)
    assert concept.superseded_by == "./c.md"
    assert conflicts[0]["other"] == {"status": "deprecated", "superseded_by": "./b.md"}


def test_unknown_fields_survive():
    concept, _, conflicts = merge_one(
        note(extra={"a": 1, "b": 1}),
        note(extra={"a": 2, "b": 1}, mine="x"),
        note(extra={"a": 1, "b": 3}),
    )
    assert concept.metadata == {"extra": {"a": 2, "b": 3}, "mine": "x"}
    assert not conflicts


class TestReviews:
    REVIEW = {"by": "human:me", "at": "2026-05-01T00:00:00Z"}

    def tier(self, base, ours, theirs):
        concept, _, _ = merge_one(base, ours, theirs)
        return trust_tier(concept.verified, concept.generated), concept

    def test_a_review_of_the_kept_text_counts(self):
        tier, _ = self.tier(
            note(), note(verified=[self.REVIEW]), note(tags=["only", "tags"])
        )
        assert tier == "Human-Reviewed"

    def test_a_review_of_the_other_text_does_not(self):
        # They reviewed the old text after we had already changed it.
        tier, concept = self.tier(
            note(), note("New.\n", MID), note(verified=[self.REVIEW])
        )
        assert tier == "Unverified"
        assert concept.generated and concept.generated.at == MID

    def test_no_review_covers_a_text_neither_side_has_seen(self):
        ahead = {"by": "human:me", "at": "2026-07-01T00:00:00Z"}  # clock ahead
        tier, concept = self.tier(
            note("One.\n\nTwo.\n"),
            note("One!\n\nTwo.\n", MID, verified=[ahead]),
            note("One.\n\nTwo!\n", NEW, verified=[self.REVIEW]),
        )
        assert tier == "Unverified"
        assert concept.verified and len(concept.verified) == 2  # history is kept


class TestWholeBundle:
    def test_a_move_meets_an_edit_and_a_new_link(self):
        link = [{"rel": "references", "target": "/t/a.md"}]
        base = {"t/a.md": note("See [b](./b.md).\n"), "t/b.md": note(node_id="kyo-b")}
        ours = {
            "x/y/a.md": note("See [b](../../t/b.md).\n"),
            "t/b.md": base["t/b.md"],
        }
        theirs = {
            "t/a.md": note("See [b](./b.md).\n\nAlso [c](./c.md).\n", NEW),
            "t/b.md": base["t/b.md"],
            "t/c.md": note(
                "To [a](./a.md).\n", node_id="kyo-c", **{"x-kyo-links": link}
            ),
        }
        files = merge(base, ours, theirs).files
        assert set(files) == {"x/y/a.md", "t/b.md", "t/c.md"}
        assert b"[b](../../t/b.md)" in files["x/y/a.md"]
        assert b"[c](../../t/c.md)" in files["x/y/a.md"]
        assert b"[a](../x/y/a.md)" in files["t/c.md"]
        assert b"target: /x/y/a.md" in files["t/c.md"]

    def test_links_to_a_file_moved_by_hand_are_repaired(self):
        base = {
            "t/a.md": note("[b](./b.md)\n"),
            "t/b.md": note(node_id="kyo-b"),
        }
        ours = {"t/a.md": base["t/a.md"], "u/b.md": base["t/b.md"]}
        files = merge(base, ours, base).files
        assert set(files) == {"t/a.md", "u/b.md"}
        assert b"[b](../u/b.md)" in files["t/a.md"]

    def test_moved_to_two_places(self):
        base = {"t/a.md": note()}
        result = merge(base, {"u/a.md": note()}, {"v/a.md": note()})
        assert list(result.files) == ["v/a.md"]

    def test_deleted_on_one_side(self):
        base = {"t/a.md": note()}
        assert merge(base, {}, base).files == {}
        result = merge(base, {}, {"t/a.md": note("Edited.\n", NEW)})
        assert result.restored == result.conflicted == ["kyo-a"]
        assert b"Edited." in result.files["t/a.md"]
        assert b"other: deleted" in result.files["t/a.md"]

    def test_losing_a_link_to_a_deleted_concept_is_not_an_edit(self):
        link = [{"rel": "references", "target": "/t/b.md"}]
        base = {
            "t/a.md": note(**{"x-kyo-links": link}),
            "t/b.md": note(node_id="kyo-b"),
        }
        result = merge(base, {"t/b.md": base["t/b.md"]}, {"t/a.md": note()})
        assert result.files == {}

    def test_two_new_concepts_with_one_path(self):
        ours = {"t/a.md": note("Mine.\n")}
        theirs = {
            "t/A.md": note("Yours.\n", node_id="kyo-b"),
            "t/c.md": note("[A](./A.md)\n", node_id="kyo-c"),
        }
        result = merge({}, ours, theirs)
        assert set(result.files) == {"t/a.md", "t/A-kyo-b.md", "t/c.md"}
        assert result.renamed == {"t/A.md": "t/A-kyo-b.md"}
        assert b"./A-kyo-b.md" in result.files["t/c.md"]

    def test_a_renamed_file_without_an_id_is_given_the_one_it_had(self):
        plain = b"---\ntype: t\ntitle: Hand\n---\nBy hand.\n"
        had = store.path_derived_id("t/A")
        result = merge(
            {}, {"t/a.md": note("Mine.\n", node_id="kyo-0")}, {"t/A.md": plain}
        )
        (renamed,) = result.renamed.values()
        concept, _ = OKFConcept.from_markdown(result.files[renamed].decode())
        assert concept.id == had

    def test_a_copied_file_does_not_take_over_the_original(self):
        base = {"t/a.md": note(), "t/z.md": note("[a](./a.md)\n", node_id="kyo-z")}
        ours = {**base, "t/a-copy.md": note()}  # cp, so the id is copied too
        result = merge(base, ours, {**base, "t/a.md": note("Edited.\n", NEW)})
        assert b"Edited." in result.files["t/a.md"]
        assert result.files["t/z.md"] == base["t/z.md"]
        copy, body = OKFConcept.from_markdown(result.files["t/a-copy.md"].decode())
        assert body == "Body.\n" and copy.id == store.path_derived_id("t/a-copy")

        # With no shared version, the plainer name is the original.
        files = merge({}, ours, {}).files
        assert files["t/a.md"] == base["t/a.md"]

    def test_names_every_system_can_store(self):
        ours = {
            "t/a: b?.md": note("See [c](./con.md).\n"),
            "t/con.md": note(node_id="kyo-c"),
            "t/caf\u00e9.md": note(node_id="kyo-d"),
            "x. /p|q.png": b"p",
        }
        theirs = {"t/cafe\u0301.md": note(node_id="kyo-e")}
        result = merge({}, ours, theirs)
        assert set(result.files) == {
            "t/a- b-.md",
            "t/_con.md",
            "t/caf\u00e9.md",
            "t/caf\u00e9-kyo-e.md",
            "x/p-q.png",
        }
        assert b"[c](./_con.md)" in result.files["t/a- b-.md"]
        assert merge(result.files, result.files, result.files).renamed == {}

    def test_a_file_and_a_folder_with_one_name(self):
        result = merge({}, {"t": b"x"}, {"t/a.md": note()})
        assert "t/a.md" in result.files and "t" not in result.files
        assert b"x" in result.files.values()

    def test_other_files(self):
        base = {"index.md": b"a\nb\nc\n", "x.png": b"\x89\xff0"}
        ours = {"index.md": b"A\nb\nc\n", "x.png": b"\x89\xff1"}
        theirs = {"index.md": b"a\nb\nC\n", "x.png": b"\x89\xff2"}
        result = merge(base, ours, theirs)
        assert result.files.pop("index.md") == b"A\nb\nC\n"
        assert sorted(result.files.values()) == [b"\x89\xff1", b"\x89\xff2"]

    def test_a_file_broken_on_one_side_loses_neither_version(self):
        broken = b"---\ntype: [\n---\nHalf done.\n"
        result = merge(
            {"t/a.md": note()}, {"t/a.md": broken}, {"t/a.md": note("Good.\n", NEW)}
        )
        assert b"Good." in result.files["t/a.md"]
        assert broken in result.files.values()


def _edit(rng, files, token):
    """One random change, marked with `token` when it adds text."""
    names = sorted(files)
    name = rng.choice(names)
    concept, body = OKFConcept.from_markdown(files[name].decode())
    lines = body.splitlines(keepends=True)
    kind = rng.choice(["add", "add", "change", "tag", "title", "move", "delete", "new"])
    at = rng.randrange(len(lines) + 1)
    if kind == "new":
        files[f"t/n{rng.randrange(4)}-{token}.md"] = note(
            f"{token}\n", node_id=f"kyo-{token}"
        )
        return token
    if kind == "delete":
        del files[name]
        return None
    if kind == "move":
        target = f"{rng.choice('tuv')}/{rng.randrange(9)}.md"
        if target not in files:
            files[target] = files.pop(name)
        return None
    if kind == "add":
        lines.insert(at, f"{token}\n")
    elif kind == "change":
        lines[min(at, len(lines) - 1)] = f"{token}\n"
    elif kind == "tag":
        concept.tags = [*concept.tags, token]
    else:
        concept.title = token
    stamp = f"2026-03-{rng.randrange(1, 28):02}T00:00:00Z"
    concept.generated = GeneratedInfo(by="x/1", at=stamp)
    files[name] = concept.to_markdown("".join(lines)).encode()
    return token


@pytest.mark.parametrize("seed", range(300))
def test_random_edits_lose_nothing(seed):
    rng = random.Random(seed)  # noqa: S311 - reproducible, not secret
    base = {
        f"t/{i}.md": note(
            "".join(f"line {i}.{n}\n" for n in range(6)), node_id=f"kyo-{i}"
        )
        for i in range(4)
    }
    sides = []
    for side in "ab":
        files = dict(base)
        for n in range(rng.randrange(1, 7)):
            if files:
                _edit(rng, files, f"{side}{n}token")
        sides.append(files)
    result = merge(base, *sides)

    ids = []
    for data in result.files.values():
        concept, _ = OKFConcept.from_markdown(data.decode())
        ids.append(concept.id)
    assert len(ids) == len(set(ids))
    assert len({name.casefold() for name in result.files}) == len(result.files)

    def tokens(files):
        return set(re.findall(r"[ab]\dtoken", b"".join(files.values()).decode()))

    assert tokens(result.files) >= tokens(sides[0]) | tokens(sides[1])
    # Merging again changes nothing: the other device just takes the result.
    for files in sides:
        assert merge(files, result.files, files).files == result.files


def test_a_conflict_is_reported_and_can_be_settled():
    result = merge(
        {"t/a.md": note("Old.\n")},
        {"t/a.md": note("Mine.\n", NEW)},
        {"t/a.md": note("Yours.\n", MID)},
    )
    file = store.bundle_dir() / "t/a.md"
    store.write_file(file, result.files["t/a.md"])
    found = lint_catalogue(checks=["conflicts"])["checks"]["conflicts"]
    assert [(i["id"], i["detail"]) for i in found["items"]] == [("kyo-a", "body")]

    # An ordinary edit leaves the record in place.
    store.update_concept("kyo-a", {"tags": ["x"]})
    assert "x-kyo-conflicts" in file.read_text()
    store.settle_conflicts("kyo-a")
    assert "x-kyo-conflicts" not in file.read_text()
    row = db.get_concept_by_id("kyo-a")
    assert row and row["tags"] == ["x"]
    assert lint_catalogue(checks=["conflicts"])["findings"] == 0
