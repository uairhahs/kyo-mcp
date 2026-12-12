"""The link graph: every concept and typed link, built fresh from the index.

Shared by the MCP server and the CLI, so both answer graph questions the
same way.
"""

from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

import networkx as nx
from kyo_mcp.database import get_all_links, query_catalog

Direction = Literal["in", "out", "both"]


def build_graph(db_path: Optional[Path] = None) -> nx.MultiDiGraph:
    """Build a fresh directed graph of every concept and link. A multigraph,
    since two nodes can be linked by several relation types."""
    graph = nx.MultiDiGraph()
    for node in query_catalog(db_path=db_path, include_body=False):
        graph.add_node(node["id"], title=node.get("title"), type=node["type"])
    for link in get_all_links(db_path=db_path):
        graph.add_edge(link["source_id"], link["target_id"], type=link["relation_type"])
    return graph


def neighborhood(
    graph: nx.MultiDiGraph,
    node_id: str,
    depth: int,
    direction: Direction = "both",
) -> List[Dict[str, Any]]:
    """The nodes within `depth` links of `node_id`, nearest first.

    Each entry is a node reached for the first time: its id, title and
    type, its `hop` count, the node it was reached `via`, the `relation` of
    that link, and the link's `direction` as seen from `via` ("out": via
    links to it; "in": it links to via). `direction` limits which links are
    followed. Ties are broken by id, so the answer is stable."""
    seen = {node_id}
    frontier = [node_id]
    found: List[Dict[str, Any]] = []
    for hop in range(1, depth + 1):
        reached: List[str] = []
        for current in frontier:
            steps: List[Tuple[str, str, str]] = []
            if direction in ("out", "both"):
                steps += [
                    (target, data.get("type", "?"), "out")
                    for _, target, data in graph.out_edges(current, data=True)
                ]
            if direction in ("in", "both"):
                steps += [
                    (source, data.get("type", "?"), "in")
                    for source, _, data in graph.in_edges(current, data=True)
                ]
            for other, relation, way in sorted(steps):
                if other in seen:
                    continue
                seen.add(other)
                reached.append(other)
                found.append(
                    {
                        "id": other,
                        "title": graph.nodes[other].get("title") or "",
                        "type": graph.nodes[other].get("type"),
                        "hop": hop,
                        "via": current,
                        "relation": relation,
                        "direction": way,
                    }
                )
        if not reached:
            break
        frontier = reached
    return found
