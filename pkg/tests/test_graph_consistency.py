"""No graph state is cached in memory: the graph view the server builds
from the SQLite index must reflect writes made by any process, with no
restart."""

import datetime

from kyo_mcp.database import create_concept, create_link
from kyo_mcp.mcp_server import build_graph


def test_graph_reflects_writes_without_restart():
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for concept_id in ("node-a", "node-b"):
        create_concept(
            {
                "id": concept_id,
                "type": "concept",
                "title": f"Graph Consistency {concept_id}",
                "generated": {"by": "test:test-script", "at": now},
            },
            markdown_body="Test content",
        )

    graph = build_graph()
    assert set(graph.nodes) == {"node-a", "node-b"}
    assert graph.number_of_edges() == 0

    # A write after the first build (as another process would make) shows
    # up in the next build.
    create_link("node-a", "node-b", "references")
    create_link("node-a", "node-b", "derives_from")
    graph = build_graph()
    assert graph.nodes["node-a"]["type"] == "concept"
    relations = {d["type"] for d in graph.get_edge_data("node-a", "node-b").values()}
    assert relations == {"references", "derives_from"}


async def test_impact_follows_dependencies_only_once(capsys):
    import json

    from kyo_mcp import store
    from kyo_mcp.cli import run
    from kyo_mcp.graph import dependency_impact
    from kyo_mcp.mcp_server import get_dependency_impact

    for name in ["base", "a", "b", "shared", "ref", "retired"]:
        store.save_concept(
            {
                "id": name,
                "type": "concept",
                "title": name,
                "status": "deprecated" if name in ("base", "retired") else "stable",
                "stale_after": "2000-01-01",
            }
        )
    for source, target in [
        ("a", "base"),
        ("b", "base"),
        ("shared", "a"),
        ("shared", "b"),
        ("base", "shared"),
        ("retired", "base"),
    ]:
        store.add_link(source, target, "depends_on")
    store.add_link("ref", "base", "references")
    result = dependency_impact("base")
    assert result["stale"] and result["total"] == 3
    assert [d["id"] for d in result["dependants"]] == ["a", "b", "shared"]
    assert result["dependants"][-1]["path"] == [
        {"from": "shared", "relation": "depends_on", "to": "a"},
        {"from": "a", "relation": "depends_on", "to": "base"},
    ]
    assert dependency_impact("base", depth=1)["total"] == 2
    assert dependency_impact("base", relations=["references"])["total"] == 1
    assert await run(["impact", "base"]) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert json.loads(await get_dependency_impact("base")) == result
