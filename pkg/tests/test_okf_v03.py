"""OKF v0.3 behaviour (docs/SPEC.md §13): timestamps and freshness, files
that aren't concepts, Kyo's x- keys, path fields as graph edges,
`superseded_by`, reviews older than the last change, and bundle metadata
and assets through import and export."""

import datetime
import os
import shutil
from pathlib import Path

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.bundle import export_bundle, import_bundle, validate_bundle
from kyo_mcp.common import freshness, parse_instant
from kyo_mcp.mcp_server import (
    create_kyo_node,
    get_node_trust_status,
    search_knowledge,
    update_kyo_node,
)
from kyo_mcp.okf_schema import parse_frontmatter
from mcp.server.mcpserver.exceptions import ToolError

FIXTURES = Path(__file__).parent / "fixtures" / "okf"
UTC = datetime.timezone.utc


def edit(path: Path, text: str) -> None:
    before = path.stat().st_mtime_ns if path.exists() else 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if path.stat().st_mtime_ns == before:
        os.utime(path, ns=(before + 1_000_000, before + 1_000_000))


def links_of(node_id):
    return {
        (link["target_id"], link["relation_type"])
        for link in db.get_links(node_id, direction="out")
    }


def id_at(path):
    return db.find_concept_by_bundle_path(path)["id"]


async def make_node(title, **kwargs):
    text = await create_kyo_node(title=title, description="d", **kwargs)
    return text.split("Node created successfully: ")[1].split(" ")[0]


# --- §5: timestamps and freshness ---------------------------------------------


class TestTimestamps:
    @pytest.mark.parametrize(
        "value, expected",
        [
            ("2026-06-30", datetime.datetime(2026, 6, 30, tzinfo=UTC)),
            ("2026-06-30T14:00:00Z", datetime.datetime(2026, 6, 30, 14, tzinfo=UTC)),
            ("2026-06-30t14:00:00z", datetime.datetime(2026, 6, 30, 14, tzinfo=UTC)),
            (
                "2026-06-30T16:00:00+02:00",
                datetime.datetime(2026, 6, 30, 14, tzinfo=UTC),
            ),
            ("2026-06-30T14:00:00", None),  # no offset: not valid in v0.3
            ("2026-02-30", None),
            ("June 30", None),
            ("", None),
            (None, None),
        ],
    )
    def test_parse_instant(self, value, expected):
        assert parse_instant(value) == expected

    @pytest.mark.parametrize(
        "value, state",
        [
            (None, "fresh"),
            ("", "fresh"),
            ("2999-01-01", "fresh"),
            ("2026-06-30", "stale"),  # now >= the start of that day
            ("2000-01-01T00:00:00Z", "stale"),
            ("soon", "malformed"),
            ("2999-01-01T00:00:00", "malformed"),
        ],
    )
    def test_freshness(self, value, state):
        now = datetime.datetime(2026, 6, 30, tzinfo=UTC)
        assert freshness(value, now) == state


# --- §3.2: files that aren't concepts -------------------------------------------


class TestNotConcepts:
    def test_a_readme_is_skipped_not_an_error(self):
        edit(store.bundle_dir() / "README.md", "# About this bundle\n")
        edit(store.bundle_dir() / "notes/AGENTS.md", "---\ntitle: no type\n---\n")
        edit(store.bundle_dir() / "a.md", "---\ntype: t\n---\nA\n")
        report = store.refresh()
        assert report["errors"] == []
        assert sorted(report["not_concepts"]) == ["README.md", "notes/AGENTS.md"]
        assert [r["bundle_path"] for r in db.query_catalog()] == ["a"]

    def test_a_concept_that_loses_its_type_is_kept(self):
        # Most likely mid-edit: keep the last version, and say so.
        file = store.bundle_dir() / "a.md"
        edit(file, "---\ntype: t\ntitle: A\n---\nA\n")
        store.refresh()
        edit(file, "---\ntitle: A\n---\nA\n")
        report = store.refresh()
        assert report["not_concepts"] == []
        assert "keeping the last indexed version" in report["errors"][0]["message"]
        assert db.find_concept_by_bundle_path("a")["title"] == "A"

    def test_symlinks_out_of_the_bundle_are_not_read(self, tmp_path):
        outside = tmp_path / "outside.md"
        outside.write_text("---\ntype: secret\n---\n")
        store.bundle_dir().mkdir(parents=True, exist_ok=True)
        (store.bundle_dir() / "link.md").symlink_to(outside)
        store.refresh()
        assert db.query_catalog() == []


# --- §4.1: Kyo's keys are x-kyo-* ---------------------------------------------


class TestKyoKeys:
    def test_a_kyo_0_2_file_keeps_its_id_and_links(self):
        root = store.bundle_dir()
        edit(root / "b.md", "---\ntype: t\nkyo_id: kyo-b\n---\nB\n")
        edit(
            root / "a.md",
            "---\ntype: t\nkyo_id: kyo-a\n"
            "kyo_links: [{rel: depends_on, target: /b.md}]\n---\nA\n",
        )
        store.refresh()
        assert links_of("kyo-a") == {("kyo-b", "depends_on")}

        # The next write moves the file to the x- names.
        store.update_concept("kyo-a", {"title": "A"})
        frontmatter, _ = parse_frontmatter((root / "a.md").read_text())
        assert frontmatter["x-kyo-id"] == "kyo-a"
        assert frontmatter["x-kyo-links"] == [{"rel": "depends_on", "target": "/b.md"}]
        assert not {"kyo_id", "kyo_links"} & set(frontmatter)
        assert links_of("kyo-a") == {("kyo-b", "depends_on")}

    def test_kyo_writes_only_x_keys(self):
        store.save_concept({"id": "kyo-a", "type": "t", "title": "A"}, "A\n")
        store.save_concept({"id": "kyo-b", "type": "t", "title": "B"}, "B\n")
        store.add_link("kyo-a", "kyo-b", "depends_on")
        info = validate_bundle(str(store.bundle_dir()))["info"]
        assert [i for i in info if i["code"] == "I203"] == []  # no unprefixed keys


# --- §6.2 and §6.4: path fields are graph edges ---------------------------------


class TestPathFields:
    def test_path_fields_that_name_a_concept_are_edges(self):
        root = store.bundle_dir()
        edit(root / "metrics/new.md", "---\ntype: Metric\n---\n")
        edit(root / "tables/orders.md", "---\ntype: Table\n---\n")
        edit(
            root / "metrics/old.md",
            "---\ntype: Metric\nstatus: deprecated\nsuperseded_by: new.md\n"
            "sources:\n- resource: /tables/orders.md\n"
            "- resource: all queries in project acme\n"
            "- resource: https://example.com/doc.md\n---\n",
        )
        store.refresh()
        assert links_of(id_at("metrics/old")) == {
            (id_at("metrics/new"), "superseded_by"),
            (id_at("tables/orders"), "derives_from"),
        }

    def test_v0_2_bundles_fall_back_to_the_root(self):
        # No root index.md, so no okf_version: a bare path may name a file
        # from the bundle root (§6.2).
        root = store.bundle_dir()
        edit(root / "tables/orders.md", "---\ntype: Table\n---\n")
        edit(root / "metrics/m.md", "---\ntype: M\nresource: tables/orders.md\n---\n")
        store.refresh()
        assert links_of(id_at("metrics/m")) == {(id_at("tables/orders"), "references")}

    def test_v0_3_bundles_resolve_from_the_file(self):
        root = store.bundle_dir()
        edit(root / "index.md", '---\nokf_version: "0.3"\n---\n')
        edit(root / "tables/orders.md", "---\ntype: Table\n---\n")
        edit(root / "metrics/m.md", "---\ntype: M\nresource: tables/orders.md\n---\n")
        assert store.refresh()["broken_links"] == 1
        assert links_of(id_at("metrics/m")) == set()


# --- §5.4: superseded_by and current knowledge ---------------------------------


class TestSupersededBy:
    @pytest.mark.asyncio
    async def test_retire_a_node_and_search_finds_its_replacement(self):
        old = await make_node("Gross margin legacy")
        new = await make_node("Gross margin")
        await update_kyo_node(old, status="deprecated", superseded_by=new)
        row = db.get_concept_by_id(old)
        assert row["superseded_by"] == f"/{db.get_concept_by_id(new)['bundle_path']}.md"
        assert (new, "superseded_by") in links_of(old)

        old_path, new_path = (
            db.get_concept_by_id(n)["bundle_path"] for n in (old, new)
        )
        everything = await search_knowledge("legacy")
        assert f"`{old_path}`" in everything and "superseded by" in everything
        current = await search_knowledge("legacy", current_only=True)
        assert f"`{new_path}`" in current and f"ID: `{old_path}`" not in current
        assert "replaced by their successors" in current
        assert "superseded by" in await get_node_trust_status(old)

        await update_kyo_node(old, superseded_by="")
        assert db.get_concept_by_id(old)["superseded_by"] is None
        assert old_path not in await search_knowledge("legacy", current_only=True)

    @pytest.mark.asyncio
    async def test_bad_replacements_are_refused(self):
        node = await make_node("A")
        with pytest.raises(ToolError, match="supersede itself"):
            await update_kyo_node(node, superseded_by=node)
        with pytest.raises(ToolError, match="not found"):
            await update_kyo_node(node, superseded_by="kyo-nope")

    @pytest.mark.asyncio
    async def test_unknown_status_is_kept_and_not_current(self):
        edit(
            store.bundle_dir() / "x.md",
            "---\ntype: t\ntitle: Odd\nstatus: archived\n---\n",
        )
        everything = await search_knowledge("Odd")
        assert "archived" in everything
        assert "Found 0" in await search_knowledge("Odd", current_only=True)
        node_id = id_at("x")
        assert "not a known status" in await get_node_trust_status(node_id)

    @pytest.mark.asyncio
    async def test_a_cycle_does_not_loop(self):
        a, b = await make_node("Loop A"), await make_node("Loop B")
        await update_kyo_node(a, status="deprecated", superseded_by=b)
        await update_kyo_node(b, status="deprecated", superseded_by=a)
        assert "Found 0" in await search_knowledge("Loop", current_only=True)


# --- §5.3: a review older than the last change doesn't count --------------------


class TestCurrentReviews:
    @pytest.mark.asyncio
    async def test_content_change_outdates_a_review_metadata_change_does_not(self):
        node = await make_node("Reviewed")
        store.verify_concept(node, {"by": "alice", "at": "2999-01-01T00:00:00Z"})
        assert "Trust Tier: Human-Reviewed" in await get_node_trust_status(node)

        # Tags, status and dates aren't the content: the review stands.
        await update_kyo_node(node, tags=["x"], stale_after="2999-06-01")
        assert db.get_concept_by_id(node)["generated"]["at"] < "2999"
        assert "Trust Tier: Human-Reviewed" in await get_node_trust_status(node)

        # Rewrite it with a review dated before the change.
        row = db.get_concept_by_id(node)
        store.save_concept(
            {
                **row,
                "verified": [{"by": "human:alice", "at": "2026-01-01T00:00:00Z"}],
                "generated": {"by": "agent/x", "at": "2026-02-01T00:00:00Z"},
            },
            merge_history=False,
        )
        status = await get_node_trust_status(node)
        assert "Trust Tier: Unverified" in status
        assert "1 earlier review(s) predate the last change" in status

    @pytest.mark.asyncio
    async def test_editing_the_body_refreshes_generated(self):
        node = await make_node("Body")
        before = db.get_concept_by_id(node)["generated"]
        await update_kyo_node(node, body="# New text\n")
        after = db.get_concept_by_id(node)["generated"]
        assert after["at"] >= before["at"]


# --- §8.1 and §3.2: bundle metadata and assets ---------------------------------


class TestBundleMetadataAndAssets:
    def test_upstream_assets_round_trip(self, tmp_path):
        result = import_bundle(str(FIXTURES / "acme_retail"))
        assert result["assets"] == 1 and result["skipped"] == []
        exported = export_bundle(str(tmp_path / "out"))
        attester = "attesters/sql_equality.py"
        assert (tmp_path / "out" / attester).read_bytes() == (
            FIXTURES / "acme_retail" / attester
        ).read_bytes()
        validation = exported["validation"]
        assert validation["conformant"]
        assert [w for w in validation["warnings"] if w["code"] == "W116"] == []

    def test_a_different_asset_in_the_store_is_kept(self, tmp_path):
        target = store.bundle_dir() / "attesters/sql_equality.py"
        edit(target, "mine\n")
        result = import_bundle(str(FIXTURES / "acme_retail"))
        assert result["assets"] == 0
        assert {
            "path": "attesters/sql_equality.py",
            "reason": "the store already has a different file here",
        } in result["skipped"]
        assert target.read_text() == "mine\n"

    def test_export_keeps_the_root_metadata(self, tmp_path):
        edit(
            store.bundle_dir() / "index.md",
            '---\nokf_version: "0.2"\ntitle: My notes\nlicense: CC-BY-4.0\n'
            "x-me-owner: team:me\n---\n# Notes\n",
        )
        store.save_concept({"id": "kyo-a", "type": "t", "title": "A"}, "A\n")
        export_bundle(str(tmp_path / "out"))
        frontmatter, _ = parse_frontmatter((tmp_path / "out" / "index.md").read_text())
        assert frontmatter == {
            "okf_version": "0.3",
            "title": "My notes",
            "license": "CC-BY-4.0",
            "x-me-owner": "team:me",
        }

    def test_overwrite_removes_old_assets(self, tmp_path):
        shutil.copytree(FIXTURES / "acme_retail", tmp_path / "acme")
        import_bundle(str(tmp_path / "acme"))
        export_bundle(str(tmp_path / "out"))
        (store.bundle_dir() / "attesters/sql_equality.py").unlink()
        export_bundle(str(tmp_path / "out"), overwrite=True)
        assert not (tmp_path / "out/attesters/sql_equality.py").exists()
