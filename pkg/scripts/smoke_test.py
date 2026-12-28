"""End-to-end smoke test: use Kyo the way a person and an agent do.

It runs the installed `kyo-cli` and `kyo-mcp` commands (in CI, the built
wheel) in a throwaway home directory, against a copy of a sample
catalogue, with a stand-in Hindsight server on localhost. Nothing outside
that directory is read or written, so it is safe to run anywhere:

    cd pkg && uv run python scripts/smoke_test.py

It checks the paths unit tests can miss between them: the bundle is
indexed, an agent creates, edits, links, searches, syncs and deletes
nodes over MCP (stdio), Claude Code memory is imported and the
SessionStart hook and a project briefing list it, and the catalogue still
exports to a valid OKF bundle. Exit status 0 means every step passed.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SAMPLE = Path(__file__).resolve().parent.parent / "tests/fixtures/okf/acme_retail"
STEPS: List[str] = []


def step(name: str) -> None:
    STEPS.append(name)
    print(f"- {name}", flush=True)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


# --- A stand-in Hindsight -------------------------------------------------------


class FakeHindsight(BaseHTTPRequestHandler):
    """Just enough of Hindsight's bank API for Kyo's sync, status, recall
    and delete paths: retained items become documents at once."""

    documents: Dict[str, Dict[str, Any]] = {}

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, status: int, body: Any = None) -> None:
        data = json.dumps(body if body is not None else {}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _route(self) -> str:
        path = urlparse(self.path).path
        match = re.match(r"^/v1/[^/]+/banks/[^/]+/(.*)$", path)
        return match.group(1) if match else ""

    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_POST(self) -> None:  # noqa: N802
        route, body = self._route(), self._body()
        if route == "memories":
            for item in body.get("items", []):
                self.documents[item["document_id"]] = {
                    "id": item["document_id"],
                    "content_hash": hashlib.sha256(
                        item["content"].encode()
                    ).hexdigest(),
                    "text": item["content"],
                }
            return self._send(
                200,
                {
                    "success": True,
                    "bank_id": "kyo",
                    "items_count": len(body.get("items", [])),
                    "async": True,
                    "operation_id": body.get("operation_id") or "op-1",
                },
            )
        if route == "memories/recall":
            words = set(str(body.get("query", "")).lower().split())
            results = [
                {
                    "id": f"m-{doc['id']}",
                    "text": doc["text"],
                    "document_id": doc["id"],
                    "metadata": {"okf_id": doc["id"]},
                }
                for doc in self.documents.values()
                if words & set(doc["text"].lower().split())
            ]
            return self._send(200, {"results": results})
        self._send(404, {"detail": f"no route {route}"})

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            return self._send(200, {"status": "healthy"})
        route = self._route()
        if route.startswith("operations/"):
            return self._send(
                200, {"id": route.split("/", 1)[1], "status": "completed"}
            )
        if route == "documents":
            docs = list(self.documents.values())
            return self._send(200, {"items": docs, "total": len(docs)})
        if route.startswith("documents/"):
            doc = self.documents.get(route.split("/", 1)[1])
            return self._send(200, doc) if doc else self._send(404)
        self._send(404, {"detail": f"no route {route}"})

    def do_DELETE(self) -> None:  # noqa: N802
        route = self._route()
        if route.startswith("documents/"):
            self.documents.pop(route.split("/", 1)[1], None)
            return self._send(200, {"success": True})
        if route.startswith("operations/"):
            return self._send(200, {"success": True})
        self._send(404)


# --- Helpers --------------------------------------------------------------------


def cli(env: Dict[str, str], *args: str, cwd: Path | None = None) -> Any:
    """Run kyo-cli; its stdout is JSON."""
    done = subprocess.run(
        ["kyo-cli", *args], env=env, capture_output=True, text=True, cwd=cwd
    )
    if done.returncode != 0:
        raise AssertionError(
            f"kyo-cli {' '.join(args)} exited {done.returncode}:\n{done.stderr}"
        )
    return json.loads(done.stdout) if done.stdout.strip() else None


def text_of(result: Any) -> str:
    check(not result.is_error, f"tool failed: {result.content}")
    return "\n".join(getattr(c, "text", "") for c in result.content)


def node_id_of(text: str) -> str:
    match = re.search(r"Node created successfully: (\S+)", text)
    check(match is not None, f"no node id in: {text}")
    return match.group(1)


# --- The run --------------------------------------------------------------------


async def agent_session(env: Dict[str, str]) -> None:
    """What an agent does over MCP."""
    params = StdioServerParameters(command="kyo-mcp", env=env)
    log = open(Path(env["HOME"]) / "kyo-mcp.log", "w")  # the server's stderr
    async with stdio_client(params, errlog=log) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            for name in (
                "search_knowledge",
                "create_kyo_node",
                "update_kyo_node",
                "link_kyo_nodes",
                "sync_to_hindsight",
                "delete_kyo_node",
            ):
                check(name in tools, f"MCP server lacks {name}")
            step(f"MCP server lists {len(tools)} tools")

            call = session.call_tool
            found = text_of(
                await call("search_knowledge", {"search_term": "orders", "limit": 3})
            )
            check("Found" in found and "0 result" not in found, found)
            step("search finds sample concepts")

            first = node_id_of(
                text_of(
                    await call(
                        "create_kyo_node",
                        {
                            "title": "Smoke refund window",
                            "description": "Refunds are accepted within 30 days",
                            "tags": ["smoke"],
                        },
                    )
                )
            )
            second = node_id_of(
                text_of(
                    await call(
                        "create_kyo_node",
                        {
                            "title": "Smoke refund policy owner",
                            "description": "The support team owns the refund rules",
                            "tags": ["smoke"],
                        },
                    )
                )
            )
            text_of(
                await call(
                    "update_kyo_node",
                    {"node_id": first, "description": "Refunds within 45 days"},
                )
            )
            text_of(
                await call(
                    "link_kyo_nodes",
                    {
                        "source_id": first,
                        "target_id": second,
                        "relation_type": "owned_by",
                    },
                )
            )
            # Answers name a node by its path, which the tools take too.
            owner = "concept/smoke-refund-policy-owner"
            node = text_of(await call("get_kyo_node", {"node_id": first}))
            check("45 days" in node and f"-> {owner}" in node, node)
            read = text_of(await call("get_kyo_node", {"node_id": owner}))
            check(second in read, read)
            step("create, update, link and read nodes")

            text_of(await call("sync_to_hindsight", {"node_id": first}))
            status = text_of(
                await call("check_hindsight_sync_status", {"node_id": first})
            )
            check("finished" in status or "complete" in status.lower(), status)
            recalled = text_of(
                await call("recall_from_hindsight", {"query": "refunds"})
            )
            check("Smoke refund window" in recalled, recalled)
            step("sync a node to Hindsight, check it, recall it")

            find_owner = {"search_term": "policy owner"}
            found = text_of(await call("search_knowledge", find_owner))
            check(owner in found, found)
            text_of(await call("delete_kyo_node", {"node_id": second}))
            gone = text_of(await call("search_knowledge", find_owner))
            check(owner not in gone, gone)
            step("delete a node")


def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="kyo-smoke-"))
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHindsight)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        bundle = home / "knowledge"
        shutil.copytree(SAMPLE, bundle)
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("KYO_")},
            "HOME": str(home),
            "XDG_DATA_HOME": str(home / ".local/share"),
            "KYO_BUNDLE_DIR": str(bundle),
            "KYO_DATA_DIR": str(home / "data"),
            "HINDSIGHT_API_BASE_URL": f"http://127.0.0.1:{server.server_port}",
        }
        env.pop("HINDSIGHT_API_KEY", None)
        concepts = (
            len(list(bundle.rglob("*.md")))
            - len(list(bundle.rglob("index.md")))
            - len(list(bundle.rglob("log.md")))
        )

        cli(env, "validate_bundle", str(bundle))
        listed = cli(env, "query_catalog")
        check(len(listed) >= concepts, f"indexed {len(listed)} of {concepts}")
        step(f"sample bundle validates and indexes ({len(listed)} concepts)")

        try:
            asyncio.run(agent_session(env))
        except BaseExceptionGroup as group:
            # A failure inside the MCP session arrives wrapped by anyio.
            while isinstance(group, BaseExceptionGroup) and len(group.exceptions) == 1:
                group = group.exceptions[0]
            raise group

        project = home / "Projects" / "Acme" / "shop"
        (project / ".git").mkdir(parents=True)
        (project / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        memory = (
            home
            / ".claude/projects"
            / re.sub(r"[^A-Za-z0-9]", "-", str(project))
            / "memory"
        )
        memory.mkdir(parents=True)
        (memory / "ship-on-fridays.md").write_text(
            "---\nname: ship-on-fridays\ndescription: Releases go out on Fridays\n"
            "metadata:\n  type: project\n---\n\nAgreed with the team.\n"
        )
        (memory / "MEMORY.md").write_text(
            "- [Ship on Fridays](ship-on-fridays.md) — release day\n"
        )
        report = cli(env, "import_claude_memory", str(memory))
        check(len(report["created"]) == 1, json.dumps(report))
        done = subprocess.run(
            ["kyo-cli", "hook", "session-start"],
            env=env,
            input=json.dumps({"cwd": str(project)}),
            capture_output=True,
            text=True,
        )
        check(done.returncode == 0 and done.stdout.strip() != "", done.stderr)
        context = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
        check("Ship on Fridays" in context and "`acme-shop`" in context, context)
        step("import Claude Code memory; the SessionStart hook lists it")

        briefing = cli(env, "briefing", "acme-shop")
        check("Ship on Fridays" in json.dumps(briefing), json.dumps(briefing))
        doctor = cli(env, "doctor")
        check(doctor["ok"], json.dumps(doctor))
        step("a project briefing lists it; doctor finds no problems")

        out = home / "export"
        cli(env, "export_bundle", str(out))
        cli(env, "validate_bundle", str(out))
        cli(env, "lint")
        step("export the catalogue to a valid OKF bundle; lint runs")
    finally:
        server.shutdown()
        shutil.rmtree(home, ignore_errors=True)
    print(f"Smoke test passed ({len(STEPS)} steps).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as e:
        print(f"Smoke test FAILED at step {len(STEPS) + 1}: {e}", file=sys.stderr)
        sys.exit(1)
