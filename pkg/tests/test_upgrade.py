"""The OKF v0.2 to v0.3 upgrade (kyo_mcp/upgrade.py), following the
specification's migration notes (docs/SPEC.md §13)."""

import json
import os
import shutil
from pathlib import Path

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.bundle import validate_bundle
from kyo_mcp.cli import run as cli_run
from kyo_mcp.okf_schema import parse_frontmatter
from kyo_mcp.upgrade import upgrade_bundle

FIXTURES = Path(__file__).parent / "fixtures" / "okf"


def edit(path: Path, text: str) -> None:
    before = path.stat().st_mtime_ns if path.exists() else 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if path.stat().st_mtime_ns == before:
        os.utime(path, ns=(before + 1_000_000, before + 1_000_000))


# --- Upgrade -----------------------------------------------------------------


@pytest.fixture
def v02_bundle(tmp_path):
    root = tmp_path / "old"
    files = {
        "index.md": "---\nokf_version: '0.2'\nlicense: MIT\n---\n# Old\n",
        "log.md": "---\ntitle: Log\n---\n# Log\n\n## 2026-01-01\n* Created.\n",
        "tables/orders.md": "---\ntype: Table\n---\n",
        "metrics/m.md": (
            "---\ntype: Metric\nkyo_id: kyo-m\n"
            "kyo_links: [{rel: uses, target: /tables/orders.md}]\n"
            "ontology: {scheme: SKOS, concept_uri: 'skos:Concept'}\n"
            "tags: sales, orders\nresource: tables/orders.md\n"
            "sources: [{resource: tables/orders.md, last_modified: '2026-01-01T00:00:00'}]\n"
            "generated: {by: agent/x, at: '2026-03-01T00:00:00'}\n"
            "verified: [{by: 'human:a', at: '2026-02-01T00:00:00Z'}]\n"
            "x-other: kept\n---\nBody.\n"
        ),
        "README.md": "# Readme\n",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


class TestUpgrade:
    def test_dry_run_changes_nothing(self, v02_bundle):
        before = {p: p.read_bytes() for p in v02_bundle.rglob("*") if p.is_file()}
        report = upgrade_bundle(str(v02_bundle))
        assert not report["written"] and report["files_changed"] == 3
        assert {
            p: p.read_bytes() for p in v02_bundle.rglob("*") if p.is_file()
        } == before

    def test_write_applies_every_step(self, v02_bundle):
        report = upgrade_bundle(str(v02_bundle), write=True, title="Old bundle")
        assert report["declared_version"] == "0.2"
        assert report["trust_lost"] == ["metrics/m.md"]

        index, body = parse_frontmatter((v02_bundle / "index.md").read_text())
        assert index == {"okf_version": "0.3", "title": "Old bundle", "license": "MIT"}
        assert body == "# Old\n"
        log = (v02_bundle / "log.md").read_text()
        assert log.startswith("# Log\n")

        meta, body = parse_frontmatter((v02_bundle / "metrics/m.md").read_text())
        assert list(meta)[:3] == ["type", "x-kyo-id", "x-kyo-links"]  # in place
        assert meta["x-kyo-id"] == "kyo-m" and "x-kyo-ontology" in meta
        assert not {"kyo_id", "kyo_links", "ontology"} & set(meta)
        assert meta["tags"] == ["sales, orders"]  # one tag, as v0.3 reads it
        assert meta["resource"] == "/tables/orders.md"
        assert meta["sources"][0]["resource"] == "/tables/orders.md"
        assert meta["sources"][0]["last_modified"] == "2026-01-01T00:00:00Z"
        assert meta["generated"]["at"] == "2026-03-01T00:00:00Z"
        assert meta["x-other"] == "kept" and body == "Body.\n"

        result = validate_bundle(str(v02_bundle))
        assert result["conformant"]
        codes = {w["code"] for w in result["warnings"]}
        assert codes == {"W120"}  # only the README, which isn't a concept
        assert [i["code"] for i in result["info"]] == ["I204"]

        assert upgrade_bundle(str(v02_bundle), write=True)["files_changed"] == 0

    def test_kyo_0_2_placeholder_sources(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HINDSIGHT_BANK", "notes")
        root = tmp_path / "b"
        root.mkdir()
        (root / "cli.md").write_text(
            "---\ntype: t\nsources: [{id: kyo-cli, resource: kyo-cli}]\n---\n"
        )
        (root / "recall.md").write_text(
            "---\ntype: t\nsources: [{id: 0b1d-mem, resource: hindsight}, "
            "{resource: 'https://example.com'}]\n---\n"
        )
        upgrade_bundle(str(root), write=True)
        cli, _ = parse_frontmatter((root / "cli.md").read_text())
        assert "sources" not in cli
        recall, _ = parse_frontmatter((root / "recall.md").read_text())
        assert recall["sources"] == [
            {"id": "hindsight", "resource": "hindsight:notes/0b1d-mem"},
            {"resource": "https://example.com"},
        ]
        assert validate_bundle(str(root))["warnings"] == []

    def test_a_bundle_with_no_index_gets_one(self, tmp_path):
        root = tmp_path / "b"
        (root / "a.md").parent.mkdir(parents=True)
        (root / "a.md").write_text("---\ntype: t\n---\n")
        report = upgrade_bundle(str(root), write=True, description="Mine.")
        assert report["files"][0] == {
            "path": "index.md",
            "changes": [
                "created",
                "okf_version: None -> '0.3'",
                "description: 'Mine.'",
            ],
        }
        assert validate_bundle(str(root))["warnings"] == []

    def test_upstream_bundles_need_nothing(self, tmp_path):
        for name in ("acme_retail", "ga4"):
            shutil.copytree(FIXTURES / name, tmp_path / name)
            assert upgrade_bundle(str(tmp_path / name))["files_changed"] == 0

    @pytest.mark.asyncio
    async def test_cli_upgrades_the_store_and_keeps_ids(self, capsys):
        root = store.bundle_dir()
        edit(root / "a.md", "---\ntype: t\nkyo_id: kyo-a\ntags: x\n---\nA\n")
        store.refresh()
        assert await cli_run(["upgrade_bundle"]) == 0
        assert json.loads(capsys.readouterr().out)["files_changed"] == 2
        assert "kyo_id" in (root / "a.md").read_text()  # a dry run
        assert await cli_run(["upgrade_bundle", "--write"]) == 0
        capsys.readouterr()
        assert "x-kyo-id: kyo-a" in (root / "a.md").read_text()
        (row,) = db.query_catalog()
        assert row["id"] == "kyo-a" and row["tags"] == ["x"]


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize(
    "index",
    [
        b"---\ntitle: Caf\xe9\n---\n\n# Mine\n",
        b"---\ntitle: [unclosed\n---\n\n# Mine\n",
        b"---\n- a list\n---\n\n# Mine\n",
    ],
    ids=["not utf-8", "broken yaml", "not a mapping"],
)
def test_an_unreadable_root_index_stops_the_upgrade(tmp_path, index, write):
    """It was taken for an empty one, and overwritten."""
    concept = b"---\ntype: t\ntags: one\n---\nText.\n"  # would be upgraded
    (tmp_path / "index.md").write_bytes(index)
    (tmp_path / "a.md").write_bytes(concept)
    with pytest.raises(ValueError, match="index.md can't be read"):
        upgrade_bundle(str(tmp_path), write=write, title="New")
    assert (tmp_path / "index.md").read_bytes() == index
    assert (tmp_path / "a.md").read_bytes() == concept


def test_a_root_index_without_frontmatter_keeps_its_text(tmp_path):
    (tmp_path / "index.md").write_text("# Mine\n", encoding="utf-8")
    upgrade_bundle(str(tmp_path), write=True)
    text = (tmp_path / "index.md").read_text(encoding="utf-8")
    assert "okf_version" in text and "# Mine" in text
