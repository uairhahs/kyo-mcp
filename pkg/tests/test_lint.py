"""The curation report (kyo_mcp/lint.py): its checks, totals, MCP tool and
CLI command."""

import datetime
import json
import os
from pathlib import Path

import pytest
from kyo_mcp import store
from kyo_mcp.cli import run as cli_run
from kyo_mcp.lint import AGENT_FIXABLE, CHECKS, URGENT, lint_catalogue


def edit(path: Path, text: str) -> None:
    before = path.stat().st_mtime_ns if path.exists() else 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if path.stat().st_mtime_ns == before:
        os.utime(path, ns=(before + 1_000_000, before + 1_000_000))


def paths(report, check):
    return [item["path"] for item in report["checks"][check]["items"]]


# --- Lint --------------------------------------------------------------------


@pytest.fixture
def messy_bundle():
    root = store.bundle_dir()
    edit(root / "README.md", "# Not a concept\n")
    edit(
        root / "good.md",
        "---\ntype: t\ndescription: Fine.\n"
        "generated: {by: agent/x, at: '2026-01-01T00:00:00Z'}\n"
        "verified: {by: 'human:a', at: '2026-01-02T00:00:00Z'}\n"
        "sources: [{resource: 'https://example.com'}]\n---\n[other](other.md)\n",
    )
    edit(root / "other.md", "---\ntype: t\ndescription: Linked.\n---\n")
    edit(root / "alone.md", "---\ntype: t\n---\nNo links.\n")
    edit(root / "broken.md", "---\ntype: t\n---\n[gone](gone.md)\n")
    edit(root / "stale.md", "---\ntype: t\nstale_after: '2000-01-01'\n---\n")
    edit(root / "bad-date.md", "---\ntype: t\nstale_after: next week\n---\n")
    edit(
        root / "outdated.md",
        "---\ntype: t\ngenerated: {by: agent/x, at: '2026-03-01T00:00:00Z'}\n"
        "verified: {by: 'human:a', at: '2026-02-01T00:00:00Z'}\n---\n",
    )
    edit(root / "retired.md", "---\ntype: t\nstatus: deprecated\n---\n")
    edit(
        root / "retired-to-nothing.md",
        "---\ntype: t\nstatus: deprecated\nsuperseded_by: /nowhere.md\n---\n",
    )
    edit(root / "odd.md", "---\ntype: t\nstatus: archived\n---\n")
    return root


class TestLint:
    def test_every_check(self, messy_bundle):
        report = lint_catalogue(
            now=datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
        )
        assert report["concepts"] == 10
        assert paths(report, "not_concepts") == ["README.md"]
        assert [i["detail"] for i in report["checks"]["broken_links"]["items"]] == [
            "gone.md"
        ]
        assert paths(report, "superseded_by_unresolved") == ["retired-to-nothing.md"]
        assert paths(report, "stale") == ["stale.md"]
        assert paths(report, "malformed_stale_after") == ["bad-date.md"]
        assert paths(report, "review_outdated") == ["outdated.md"]
        assert paths(report, "deprecated_without_replacement") == ["retired.md"]
        assert paths(report, "unknown_status") == ["odd.md"]
        assert "good.md" not in paths(report, "orphans")
        assert "other.md" not in paths(report, "orphans")
        assert "alone.md" in paths(report, "orphans")
        assert "good.md" not in paths(report, "no_description")
        assert "good.md" not in paths(report, "no_sources")
        assert "good.md" not in paths(report, "unverified")
        assert "outdated.md" in paths(report, "unverified")
        assert report["findings"] == sum(c["total"] for c in report["checks"].values())

    def test_total_counts_past_the_limit(self, messy_bundle):
        report = lint_catalogue(limit=2, checks=["no_sources"])
        assert list(report["checks"]) == ["no_sources"]
        assert report["checks"]["no_sources"]["total"] == 9
        assert len(report["checks"]["no_sources"]["items"]) == 2

    def test_check_groups_are_checks(self):
        assert set(URGENT) < set(AGENT_FIXABLE) < set(CHECKS)

    def test_sources_on_the_host_are_not_broken_links(self):
        root = store.bundle_dir()
        edit(
            root / "a.md",
            "---\ntype: t\nsources:\n"
            "- resource: /home/me/repo/README.md\n"
            "- resource: ~/repo/notes.md\n"
            "- resource: /concept/gone.md\n"
            "- resource: gone.md\n---\n",
        )
        items = lint_catalogue(checks=["broken_links"])["checks"]["broken_links"]
        assert [i["detail"] for i in items["items"]] == [
            "sources: /concept/gone.md",
            "sources: gone.md",
        ]

    def test_a_bundle_folder_named_like_a_host_one_wins(self):
        root = store.bundle_dir()
        edit(root / "home" / "here.md", "---\ntype: t\n---\n")
        edit(
            root / "a.md",
            "---\ntype: t\nsources: [{resource: /home/gone.md}]\n---\n",
        )
        report = lint_catalogue(checks=["broken_links"])
        assert report["checks"]["broken_links"]["total"] == 1

    def test_duplicates(self):
        root = store.bundle_dir()
        edit(root / "a.md", "---\ntype: t\ntitle: Push\ndescription: To all.\n---\n")
        edit(
            root / "b.md",
            "---\ntype: u\ntitle: push\ndescription: 'To  ALL.'\n---\n",
        )
        # Another subject, a retired copy, and two with nothing to compare.
        edit(root / "c.md", "---\ntype: t\ntitle: Push\ndescription: Bikes.\n---\n")
        edit(
            root / "d.md",
            "---\ntype: t\ntitle: Push\ndescription: To all.\n"
            "status: deprecated\nsuperseded_by: /a.md\n---\n",
        )
        edit(root / "e.md", "---\ntype: t\ntitle: Bare\n---\n")
        edit(root / "f.md", "---\ntype: t\ntitle: Bare\n---\n")
        report = lint_catalogue(checks=["duplicates"])
        assert paths(report, "duplicates") == ["b.md"]
        assert report["checks"]["duplicates"]["items"][0]["detail"].startswith(
            "same as "
        )

    def test_similar_titles(self):
        root = store.bundle_dir()
        for name, title, extra in (
            ("a", "Push to all remotes", "description: One."),
            ("b", "push to all remotes.", "description: Two."),
            ("c", "Push to all remotes", "description: One."),  # a duplicate of a
            ("d", "Push to all remotes!", "status: deprecated"),
            ("e", "Push to some remotes", "description: One."),
            ("f", "'...'", "description: One."),
            ("g", "'!'", "description: One."),
        ):
            edit(root / f"{name}.md", f"---\ntype: t\ntitle: {title}\n{extra}\n---\n")
        report = lint_catalogue(checks=["duplicates", "similar_titles"])
        assert paths(report, "duplicates") == ["c.md"]
        assert paths(report, "similar_titles") == ["b.md"]
        assert "similar_titles" not in URGENT

    def test_unknown_check(self):
        with pytest.raises(ValueError, match="Unknown check"):
            lint_catalogue(checks=["vibes"])

    @pytest.mark.asyncio
    async def test_mcp_tool(self, messy_bundle):
        from kyo_mcp.mcp_server import lint_catalogue as tool
        from mcp.server.mcpserver.exceptions import ToolError

        text = await tool(checks=["orphans"], limit=1)
        assert "orphans (" in text and "... and" in text
        with pytest.raises(ToolError, match="Unknown check"):
            await tool(checks=["vibes"])
        # Its description names every check.
        assert all(name in tool.__doc__ for name in CHECKS)

    @pytest.mark.asyncio
    async def test_cli(self, messy_bundle, capsys):
        assert await cli_run(["lint", "--check", "stale"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["checks"]["stale"]["total"] == 1
        assert await cli_run(["lint", "--check", "stale", "--strict"]) == 1
        capsys.readouterr()


def test_a_root_index_that_is_not_utf8_is_unreadable():
    root = store.bundle_dir()
    edit(root / "a.md", "---\ntype: t\n---\n")
    assert paths(lint_catalogue(), "unreadable") == []  # no index.md is fine
    edit(root / "index.md", '---\nokf_version: "0.3"\ntitle: Café\n---\n')
    assert paths(lint_catalogue(), "unreadable") == []
    (root / "index.md").write_bytes(b"---\ntitle: Caf\xe9\n---\n")
    report = lint_catalogue()
    assert paths(report, "unreadable") == ["index.md"]
    assert "utf-8" in report["checks"]["unreadable"]["items"][0]["detail"]
