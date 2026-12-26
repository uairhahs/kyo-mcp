"""Tests for the kyo-cli command, which pi's kyo-memory-manager extension
drives by parsing its JSON output."""

import io
import json
from unittest.mock import AsyncMock, patch

import pytest
from kyo_mcp.bridge import BridgeLayer
from kyo_mcp.cli import run


async def run_cli(capsys, *argv: str):
    code = await run(list(argv))
    out, err = capsys.readouterr()
    return code, json.loads(out) if out else None, json.loads(err) if err else None


@pytest.mark.asyncio
async def test_create_concept_reports_id_as_json(capsys):
    code, out, _ = await run_cli(
        capsys, "create_concept", "Label", "Summary", "--content=body with spaces"
    )
    assert code == 0
    assert out["created"] is True
    assert out["concept_id"].startswith("kyo-")

    _, concept, _ = await run_cli(capsys, "get_concept", out["concept_id"])
    assert concept["title"] == "Label"
    assert concept["body_text"] == "body with spaces"


@pytest.mark.asyncio
async def test_missing_concept_is_an_error(capsys):
    code, out, err = await run_cli(capsys, "get_concept", "nope")
    assert code == 1
    assert out is None
    assert "not found" in err["error"]


@pytest.mark.asyncio
async def test_trigger_reflection_on_concept(capsys):
    _, created, _ = await run_cli(capsys, "create_concept", "Caddy", "Reverse proxy")
    with patch.object(
        BridgeLayer,
        "trigger_reflection",
        AsyncMock(return_value={"observations": ["x"]}),
    ) as reflect:
        code, out, _ = await run_cli(
            capsys, "trigger_reflection", "--concept-id", created["concept_id"]
        )
    assert code == 0
    reflect.assert_awaited_once_with("Caddy: Reverse proxy")
    assert out["result"] == {"observations": ["x"]}


@pytest.mark.asyncio
async def test_trigger_reflection_on_query(capsys):
    with patch.object(
        BridgeLayer, "trigger_reflection", AsyncMock(return_value={})
    ) as reflect:
        code, out, _ = await run_cli(capsys, "trigger_reflection", "homelab", "network")
    assert code == 0
    reflect.assert_awaited_once_with("homelab network")


@pytest.mark.asyncio
async def test_trigger_reflection_needs_input(capsys):
    code, _, err = await run_cli(capsys, "trigger_reflection")
    assert code == 1
    assert "query" in err["error"]


@pytest.mark.asyncio
async def test_trigger_reflection_unknown_concept(capsys):
    code, _, err = await run_cli(capsys, "trigger_reflection", "--concept-id", "nope")
    assert code == 1
    assert "not found" in err["error"]


@pytest.mark.asyncio
async def test_delete_concept_removes_it_everywhere(capsys):
    _, created, _ = await run_cli(capsys, "create_concept", "Gone", "Soon")
    concept_id = created["concept_id"]
    with patch.object(
        BridgeLayer,
        "delete_concept_from_memory_systems",
        AsyncMock(return_value={"hindsight": "deleted", "mnemosyne": "untracked"}),
    ):
        code, out, _ = await run_cli(capsys, "delete_concept", concept_id)
    assert code == 0
    assert out == {
        "deleted": True,
        "concept_id": concept_id,
        "hindsight": "deleted",
        "mnemosyne": "untracked",
    }
    code, _, err = await run_cli(capsys, "get_concept", concept_id)
    assert code == 1


@pytest.mark.asyncio
async def test_delete_concept_kept_when_remote_delete_fails(capsys):
    _, created, _ = await run_cli(capsys, "create_concept", "Kept", "Here")
    concept_id = created["concept_id"]

    async def fail(self, node_id):
        self.last_error = "Hindsight down"
        return {"hindsight": "error", "mnemosyne": "untracked"}

    with patch.object(BridgeLayer, "delete_concept_from_memory_systems", fail):
        code, _, err = await run_cli(capsys, "delete_concept", concept_id)
    assert code == 1
    assert "Hindsight down" in err["error"]
    code, _, _ = await run_cli(capsys, "get_concept", concept_id)
    assert code == 0

    code, out, _ = await run_cli(capsys, "delete_concept", concept_id, "--local-only")
    assert code == 0
    assert out == {"deleted": True, "concept_id": concept_id}


@pytest.mark.asyncio
async def test_refresh_reports_its_own_pass(capsys):
    """Regression: run() refreshed before every command, so `refresh`
    printed a second, no-op pass and hid what the first one did."""
    from kyo_mcp.database import create_concept

    # An index-only row has no file yet, so a refresh writes one.
    create_concept({"id": "kyo-unfiled", "type": "t", "title": "Unfiled"}, "x\n")
    assert await run(["refresh"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["written"] == 1 and report["indexed"] == 1


@pytest.mark.asyncio
async def test_search_filters_by_type_and_matches_tags(capsys):
    # pi's lesson recall: concepts of type "lesson" tagged with the repo name.
    _, lesson, _ = await run_cli(
        capsys,
        "create_concept",
        "stateVersion is set",
        "Check modules/common/default.nix before reporting it missing",
        "--type=lesson",
        "--tag=isshin",
        "--tag=audit",
    )
    await run_cli(capsys, "create_concept", "isshin", "The NixOS fleet repo")

    code, out, _ = await run_cli(capsys, "search_concepts", "isshin", "--type=lesson")
    assert code == 0
    assert [c["id"] for c in out] == [lesson["concept_id"]]
    assert out[0]["tags"] == ["isshin", "audit"]

    _, none, _ = await run_cli(capsys, "search_concepts", "korin", "--type=lesson")
    assert none == []


@pytest.mark.asyncio
async def test_search_concepts_filters_and_snippets(capsys):
    from kyo_mcp import store

    _, first, _ = await run_cli(
        capsys,
        "create_concept",
        "Rotation Runbook",
        "Rotate signing keys",
        "--type=playbook",
        "--tag=security",
        "--tag=release",
        "--content=Store the offline yubikey in the safe before rotating.",
    )
    _, second, _ = await run_cli(
        capsys,
        "create_concept",
        "Legacy Runbook",
        "Old rotation steps",
        "--type=playbook",
        "--tag=security",
    )
    store.update_concept(
        second["concept_id"],
        {
            "status": "deprecated",
            "superseded_by": f"/{store.db.get_concept_by_id(first['concept_id'])['bundle_path']}.md",
            "stale_after": "2000-01-01",
        },
    )
    await run_cli(capsys, "verify_concept", first["concept_id"], "--by=alice")

    code, by_tag, _ = await run_cli(
        capsys, "search_concepts", "--tag=security", "--tag=release"
    )
    assert code == 0
    assert [c["id"] for c in by_tag] == [first["concept_id"]]

    code, by_snippet, _ = await run_cli(capsys, "search_concepts", "yubikey")
    assert code == 0
    assert "**yubikey**" in by_snippet[0]["match_snippet"].lower()

    code, stale, _ = await run_cli(capsys, "search_concepts", "--stale-only")
    assert code == 0
    assert [c["id"] for c in stale] == [second["concept_id"]]

    code, current, _ = await run_cli(
        capsys, "search_concepts", "Legacy", "--current-only"
    )
    assert code == 0
    assert [c["id"] for c in current] == [first["concept_id"]]

    code, reviewed, _ = await run_cli(
        capsys, "search_concepts", "--trust-tier=Human-Reviewed"
    )
    assert code == 0
    assert [c["id"] for c in reviewed] == [first["concept_id"]]


@pytest.mark.asyncio
async def test_stats_command(capsys):
    await run_cli(
        capsys,
        "create_concept",
        "Alpha",
        "First",
        "--type=lesson",
        "--tag=kyo",
        "--tag=search",
    )
    code, out, _ = await run_cli(capsys, "stats", "--tag-limit=1")
    assert code == 0
    assert out["concepts"] == 1
    assert out["types"] == {"lesson": 1}
    assert out["total_tags"] == 2
    assert len(out["tags"]) == 1


@pytest.mark.asyncio
async def test_sync_and_consolidation_failures_exit_nonzero(capsys):
    _, created, _ = await run_cli(capsys, "create_concept", "Node", "Desc")
    cid = created["concept_id"]

    async def fail_sync(self, concept):
        self.last_error = "backend unavailable"
        return False

    async def fail_consolidate(self):
        self.last_error = "consolidation rejected"
        return False

    with patch.object(BridgeLayer, "sync_concept_to_hindsight", fail_sync):
        code, out, err = await run_cli(capsys, "sync_to_hindsight", cid)
    assert code == 1 and out is None and "backend unavailable" in err["error"]

    with patch.object(BridgeLayer, "sync_concept_to_mnemosyne", fail_sync):
        code, out, err = await run_cli(capsys, "sync_to_mnemosyne", cid)
    assert code == 1 and out is None and "backend unavailable" in err["error"]

    with patch.object(BridgeLayer, "trigger_consolidation", fail_consolidate):
        code, out, err = await run_cli(capsys, "trigger_consolidation")
    assert code == 1 and out is None and "consolidation rejected" in err["error"]


@pytest.mark.asyncio
async def test_create_update_links_path_and_trust_status(capsys):
    code, a, _ = await run_cli(
        capsys,
        "create_concept",
        "Primary",
        "Primary guide",
        "--status=draft",
        "--stale-after=2999-01-01",
        "--resource-uri=https://example.com/primary",
        "--source=https://example.com/spec",
        '--source={"resource":"session 2026-12-10","title":"Notes"}',
    )
    assert code == 0
    a_id = a["concept_id"]

    _, a_node, _ = await run_cli(capsys, "get_concept", a_id)
    assert a_node["status"] == "draft"
    assert a_node["stale_after"] == "2999-01-01"
    assert a_node["resource"] == {"uri": "https://example.com/primary"}
    assert [s["resource"] for s in a_node["sources"]] == [
        "https://example.com/spec",
        "session 2026-12-10",
    ]

    code, b, _ = await run_cli(capsys, "create_concept", "Secondary", "Second guide")
    b_id = b["concept_id"]
    code, c, _ = await run_cli(capsys, "create_concept", "Tertiary", "Third guide")
    c_id = c["concept_id"]

    # Update fields, keep verification on metadata-only edit.
    await run_cli(capsys, "verify_concept", a_id, "--by=alice")
    code, updated, _ = await run_cli(
        capsys,
        "update_concept",
        a_id,
        "--status=stable",
        "--tag=core",
        "--clear-sources",
    )
    assert code == 0 and updated["updated"] is True
    _, status, _ = await run_cli(capsys, "trust_status", a_id)
    assert status["trust_tier"] == "Human-Reviewed"
    assert status["status"] == "stable"
    assert status["sources_count"] == 0
    assert status["freshness"] == "fresh"

    code, _, err = await run_cli(capsys, "update_concept", a_id)
    assert code == 1 and "Nothing to update" in err["error"]

    # Links, get_links, find_path (directed + undirected), and delete_link.
    await run_cli(capsys, "create_link", a_id, b_id, "depends_on")
    await run_cli(capsys, "create_link", b_id, c_id, "references")

    code, links, _ = await run_cli(capsys, "get_links", b_id)
    assert code == 0 and len(links) == 2

    code, path, _ = await run_cli(capsys, "find_path", a_id, c_id)
    assert code == 0 and path["found"] is True
    assert [n["id"] for n in path["path"]] == [a_id, b_id, c_id]
    assert [s["relation"] for s in path["steps"]] == ["depends_on", "references"]

    code, no_path, _ = await run_cli(capsys, "find_path", c_id, a_id)
    assert code == 0 and no_path["found"] is False

    code, undir, _ = await run_cli(capsys, "find_path", c_id, a_id, "--undirected")
    assert code == 0 and undir["found"] is True
    assert [s["direction"] for s in undir["steps"]] == ["backward", "backward"]

    code, near, _ = await run_cli(capsys, "neighborhood", b_id, "--depth", "1")
    assert code == 0 and near["total"] == 2
    assert {(n["id"], n["direction"]) for n in near["nodes"]} == {
        (a_id, "in"),
        (c_id, "out"),
    }
    code, _, err = await run_cli(capsys, "neighborhood", "kyo-missing")
    assert code == 1 and "not found" in err["error"]

    code, moved, _ = await run_cli(capsys, "move_concept", c_id, "--to", "archive/c")
    assert code == 0 and moved["to"] == "archive/c" and b_id in moved["updated"]
    code, path, _ = await run_cli(capsys, "find_path", a_id, c_id)
    assert path["found"] is True  # the link followed the move
    code, _, err = await run_cli(capsys, "move_concept", c_id, "--to", "../x")
    assert code == 1 and "not a valid" in err["error"]

    code, unlinked, _ = await run_cli(
        capsys, "delete_link", a_id, b_id, "--relation=depends_on"
    )
    assert code == 0 and unlinked["removed"] == 1

    code, _, err = await run_cli(capsys, "unlink_concepts", a_id, b_id)
    assert code == 1 and "No matching link" in err["error"]


async def test_guarded_cli_edit(capsys):
    _, created, _ = await run_cli(capsys, "create_concept", "Guard", "Test")
    node = created["concept_id"]
    _, row, _ = await run_cli(capsys, "get_concept", node)
    args = ("update_concept", node, "--expected-revision", row["revision"])
    assert (await run_cli(capsys, *args, "--tag", "added"))[0] == 0
    code, _, err = await run_cli(capsys, *args, "--content", "lost")
    assert code == 1 and "Revision conflict" in err["error"]


async def test_partial_cli_reads_and_edits(capsys):
    body = "# First\nkeep\n# Other\nchange\n# Other\nmore\n"
    _, created, _ = await run_cli(
        capsys, "create_concept", "Note", "Test", "--content", body, "--tag", "keep"
    )
    node = created["concept_id"]
    _, part, _ = await run_cli(capsys, "get_concept", node, "--section", "Other")
    assert part["partial"] and part["omitted_sections"] == ["First"]
    assert "more" in part["body_text"] and "keep" not in part["body_text"]
    edit = ("update_concept", node, "--old-text")
    for old in ["missing", "Other"]:
        assert (await run_cli(capsys, *edit, old, "--new-text", "bad"))[0] == 1
    assert (
        await run_cli(capsys, *edit, "change", "--new-text", "done", "--add-tag", "a")
    )[0] == 0
    assert not (await run_cli(capsys, "update_concept", node, "--add-tag", "a"))[1][
        "updated"
    ]
    _, row, _ = await run_cli(capsys, "get_concept", node)
    assert row["body_text"] == body.replace("change", "done")
    assert row["tags"] == ["keep", "a"]


async def test_doctor_does_not_initialize_or_sync(capsys, tmp_path, monkeypatch):
    root = tmp_path / "unmounted"
    monkeypatch.setenv("KYO_BUNDLE_DIR", str(root))
    monkeypatch.setenv("KYO_DB_PATH", str(tmp_path / "absent" / "db"))
    with patch("kyo_mcp.sync.after_command") as trigger:
        code, out, _ = await run_cli(capsys, "doctor")
    trigger.assert_not_called()
    assert code == 0 and not out["ok"]
    assert out["index"]["source"] == "KYO_DB_PATH"
    assert out["bundle"]["source"] == "KYO_BUNDLE_DIR"
    assert not root.exists() and not (tmp_path / "absent").exists()


async def test_doctor_reports_mismatch_without_private_data(
    capsys, tmp_path, monkeypatch
):
    from kyo_mcp import history, store

    await run_cli(capsys, "create_concept", "PrivateTitle", "PrivateBody")
    wrong = tmp_path / "wrong"
    monkeypatch.setenv("KYO_BUNDLE_DIR", str(wrong))
    repo = store.history_repository()
    repo.mkdir()
    (repo / history.DEVICE_FILE).write_text("PrivateDevice")
    (repo.parent / "sync.json").write_text('{"blocked": true, "error": "PrivateError"}')
    _, out, _ = await run_cli(capsys, "doctor")
    codes = {p["code"] for p in out["problems"]}
    assert {"wrong_bundle", "sync_blocked"} <= codes
    assert not wrong.exists()
    assert "Private" not in json.dumps(out["problems"] + [out["sync"]])


def pipe(monkeypatch, data: bytes) -> None:
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data)))


@pytest.mark.asyncio
async def test_content_file_keeps_unicode_and_newlines(capsys, monkeypatch, tmp_path):
    body = "# 決定\n\nline — é\n\n\n"
    file = tmp_path / "my body.md"
    file.write_bytes(body.encode())
    _, out, _ = await run_cli(
        capsys, "create_concept", "L", "S", "--content-file", str(file)
    )
    _, concept, _ = await run_cli(capsys, "get_concept", out["concept_id"])
    assert concept["body_text"] == body

    pipe(monkeypatch, b"\xef\xbb\xbffrom\r\nstdin \xe2\x9c\x93\r\n")
    code, _, _ = await run_cli(
        capsys, "update_concept", out["concept_id"], "--content-file", "-"
    )
    _, concept, _ = await run_cli(capsys, "get_concept", out["concept_id"])
    assert code == 0 and concept["body_text"] == "from\nstdin ✓\n"


@pytest.mark.asyncio
async def test_content_file_refuses_bad_input_before_writing(
    capsys, monkeypatch, tmp_path
):
    _, out, _ = await run_cli(capsys, "create_concept", "L", "S", "--content", "keep")
    node_id = out["concept_id"]
    good = tmp_path / "good.md"
    good.write_text("new", encoding="utf-8")
    pipe(monkeypatch, b"")
    for argv, message in [
        (["--content-file", "-"], "stdin is empty"),
        (["--content-file", str(tmp_path / "none.md")], "Can't read"),
        (["--content-file", str(tmp_path)], "Can't read"),
        (
            ["--content-file", str(good), "--old-text", "keep", "--new-text", "x"],
            "without --content",
        ),
    ]:
        code, _, err = await run_cli(capsys, "update_concept", node_id, *argv)
        assert code == 1 and message in err["error"]
    good.write_bytes(b"\xff\xfe")
    code, _, err = await run_cli(
        capsys, "create_concept", "Bad", "S", "--content-file", str(good)
    )
    assert code == 1 and "not UTF-8" in err["error"]
    with pytest.raises(SystemExit):
        await run(["update_concept", node_id, "--content", "", "--content-file", "-"])
    capsys.readouterr()
    _, concept, _ = await run_cli(capsys, "get_concept", node_id)
    assert concept["body_text"] == "keep"
    _, stats, _ = await run_cli(capsys, "stats")
    assert stats["concepts"] == 1


async def test_create_concept_with_links(capsys):
    _, out, _ = await run_cli(capsys, "create_concept", "Target", "T")
    target = out["concept_id"]
    code, out, _ = await run_cli(
        capsys, "create_concept", "New", "N", "--link", f"{target}=depends_on"
    )
    assert code == 0 and out["links"] == 1
    _, links, _ = await run_cli(capsys, "get_links", out["concept_id"])
    assert target in json.dumps(links) and "depends_on" in json.dumps(links)
    code, _, _ = await run_cli(
        capsys, "create_concept", "Never", "N", "--link", "kyo-missing"
    )
    assert code == 1
    _, stats, _ = await run_cli(capsys, "stats")
    assert stats["concepts"] == 2 and stats["version"]


async def test_doctor_reports_versions_and_a_refused_sync(capsys):
    from kyo_mcp import store

    await run_cli(capsys, "create_concept", "A", "B")
    _, out, _ = await run_cli(capsys, "doctor")
    assert out["ok"] and out["version"]["running"] == out["version"]["newest_used"]
    assert not out["sync"]["refused"]
    await run_cli(capsys, "sync", "refuse", "--reason", "Resilio does it")
    store.version_record().write_text("999.0.0\n")
    _, out, _ = await run_cli(capsys, "doctor")
    assert out["sync"]["refused_reason"] == "Resilio does it"
    assert [p["code"] for p in out["problems"]] == ["outdated_kyo"]


async def test_create_concept_names_close_ones(capsys):
    for n in range(12):
        await run_cli(capsys, "create_concept", f"Filler{n}", f"About thing{n}")
    _, first, _ = await run_cli(
        capsys, "create_concept", "Sync service hangs", "On restart"
    )
    assert first["close"] == []
    _, out, _ = await run_cli(
        capsys, "create_concept", "Sync service hangs again", "On stop"
    )
    assert [c["id"] for c in out["close"]] == [first["concept_id"]]
