"""MCP tool annotations: every tool has a title and hints that say whether
it only reads, may destroy, can be repeated, or reaches outside the
catalogue (Hindsight, Mnemosyne)."""

import asyncio
import inspect

READ_ONLY = {
    "get_dependency_impact",
    "get_project_briefing",
    "get_kyo_node",
    "get_node_links",
    "find_path",
    "get_neighborhood",
    "search_knowledge",
    "catalogue_stats",
    "get_node_trust_status",
    "check_hindsight_sync_status",
    "recall_from_hindsight",
    "validate_okf_bundle",
    "lint_catalogue",
}
DESTRUCTIVE = {
    "update_kyo_node",
    "move_kyo_node",
    "delete_kyo_node",
    "unlink_kyo_nodes",
    "sync_all_to_memory_systems",
    "export_okf_bundle",
    "import_okf_bundle",
    "refresh_okf_bundle",
}


def test_every_tool_is_annotated():
    from kyo_mcp.mcp_server import mcp

    tools = asyncio.run(mcp.list_tools())
    assert {t.name for t in tools} >= READ_ONLY | DESTRUCTIVE
    for tool in tools:
        notes = tool.annotations
        assert tool.title and notes and notes.title == tool.title, tool.name
        assert notes.read_only_hint == (tool.name in READ_ONLY), tool.name
        assert notes.destructive_hint == (tool.name in DESTRUCTIVE), tool.name
        assert tool.description, tool.name
    open_world = {t.name for t in tools if t.annotations.open_world_hint}
    assert open_world == {
        t.name
        for t in tools
        if "hindsight" in t.name
        or "mnemosyne" in t.name
        or "memory" in t.name
        or t.name in ("trigger_reflection", "trigger_consolidation", "delete_kyo_node")
    }


def test_tool_docstrings_are_literal():
    from kyo_mcp import mcp_server

    for name in READ_ONLY | DESTRUCTIVE:
        assert inspect.getdoc(getattr(mcp_server, name)), name


def test_hindsight_tools_are_dropped_without_hindsight(monkeypatch):
    """Without HINDSIGHT_API_BASE_URL the server doesn't offer tools that
    can only fail; the catalogue and Mnemosyne tools stay."""
    from kyo_mcp import mcp_server

    tools = mcp_server.mcp._tool_manager._tools
    monkeypatch.setattr(mcp_server.mcp._tool_manager, "_tools", dict(tools))
    monkeypatch.delenv("HINDSIGHT_API_BASE_URL")
    assert mcp_server.drop_unconfigured_tools() == list(mcp_server.HINDSIGHT_TOOLS)
    names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert not names & set(mcp_server.HINDSIGHT_TOOLS)
    assert {"search_knowledge", "delete_kyo_node", "sync_to_mnemosyne"} <= names
    assert "sync_all_to_memory_systems" in names


def test_hindsight_tools_stay_with_hindsight():
    from kyo_mcp import mcp_server

    assert mcp_server.drop_unconfigured_tools() == []


def test_mnemosyne_and_sync_all_dropped_when_unavailable(monkeypatch):
    from kyo_mcp import mcp_server

    tools = mcp_server.mcp._tool_manager._tools
    monkeypatch.setattr(mcp_server.mcp._tool_manager, "_tools", dict(tools))
    monkeypatch.setattr(mcp_server, "mnemosyne_available", lambda: False)
    monkeypatch.delenv("HINDSIGHT_API_BASE_URL")
    dropped = set(mcp_server.drop_unconfigured_tools())
    assert dropped == (
        set(mcp_server.HINDSIGHT_TOOLS)
        | set(mcp_server.MNEMOSYNE_TOOLS)
        | {"sync_all_to_memory_systems"}
    )
    names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert not names & dropped
    assert "search_knowledge" in names
