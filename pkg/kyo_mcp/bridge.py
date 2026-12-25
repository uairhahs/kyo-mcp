"""Bridge layer connecting OKF v0.3 to Mnemosyne and Hindsight.

This module provides functions to sync OKF concepts to external memory systems:
- Mnemosyne: Spaced repetition for long-term retention
- Hindsight: Fact extraction, reflection, and consolidation

Usage:
    from kyo_mcp.bridge import BridgeLayer

    bridge = BridgeLayer()
    await bridge.sync_concept_to_mnemosyne(concept)
    await bridge.sync_concept_to_hindsight(concept)
    await bridge.trigger_consolidation()
"""

import asyncio
import contextvars
import hashlib
import importlib.util
import json
import logging
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from kyo_mcp import store
from kyo_mcp.bundle_format import is_valid_kyo_id, strip_links_block
from kyo_mcp.common import GENERATOR, now_iso, parse_instant
from kyo_mcp.database import (
    clear_hindsight_operation,
    clear_pending_deletion,
    fail_hindsight_operation,
    get_concept_by_id,
    get_failed_hindsight_operation,
    get_hindsight_operation,
    get_mnemosyne_memory_id,
    get_pending_deletion,
    get_sync_hash,
    holds_hindsight_copy,
    list_pending_deletions,
    list_pending_hindsight_operations,
    query_catalog,
    record_pending_deletion_failure,
    set_hindsight_operation,
    set_mnemosyne_memory_id,
    set_sync_hash,
    touch_concept,
)
from kyo_mcp.okf_schema import (
    OKFConcept,
    is_current_status,
)

logger = logging.getLogger(__name__)


def _content_hash(content: str) -> str:
    """Hash of the exact text handed to a memory system, so a resync of an
    unchanged concept can be recognized and skipped instead of resyncing
    every node on every call regardless of whether anything actually
    changed."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def mnemosyne_content(concept: OKFConcept, body: Optional[str]) -> str:
    """The text stored in Mnemosyne for a concept: its title and description,
    plus its markdown body when it adds detail beyond the default body."""
    content = f"{concept.title}: {concept.description or ''}"
    text = strip_links_block(body or "").strip()
    if text and text != concept.default_body().strip():
        content += f"\n\n{text}"
    return content


def hindsight_content(concept: OKFConcept, body: Optional[str]) -> str:
    """The text retained in Hindsight for a concept: its title, description
    and tags, then its markdown body, which is where most of a concept's
    facts are. A body that only repeats the title and description (the
    default one Kyo generates) is left out, so such a node's content is
    unchanged from before bodies were sent. Kyo's generated links section
    is not knowledge and is never sent."""
    content = f"{concept.title}: {concept.description or ''}"
    if concept.tags:
        content += f"\nTags: {', '.join(concept.tags)}"
    # A status other than stable is part of the text, so changing it
    # changes the content hash and the document is retained again with the
    # tags hindsight_tags gives it. Stable is the default and adds nothing,
    # which keeps the hash of every stable node as it was.
    if (concept.status or "stable") != "stable":
        content += f"\nStatus: {concept.status}"
        if concept.superseded_by:
            content += f"\nSuperseded by: {concept.superseded_by}"
    text = strip_links_block(body or "").strip()
    if text and text != concept.default_body().strip():
        content += f"\n\n{text}"
    return content


# The tag on the Hindsight document of a node that is not current knowledge
# (deprecated, or a status Kyo doesn't know; §5.4). Recall leaves memories
# carrying it out unless asked for them, the way search_knowledge's
# current_only does locally. Kyo's own tags start with "kyo:", which
# materialize_from_hindsight does not copy onto a node.
NOT_CURRENT_TAG = "kyo:not-current"
KYO_TAG_PREFIX = "kyo:"


def hindsight_tags(concept: OKFConcept) -> List[str]:
    """The tags a concept's Hindsight document carries: its own, plus
    NOT_CURRENT_TAG when it is not current knowledge."""
    tags = list(concept.tags or [])
    if not is_current_status(concept.status):
        tags.append(NOT_CURRENT_TAG)
    return tags


def _node_id(concept: OKFConcept) -> str:
    """The concept's node id. Every concept in the catalogue has one; a
    concept read from a bundle without `x-kyo-id` is given one when it is
    indexed, before anything syncs it."""
    if not concept.id:
        raise ValueError("concept has no node id")
    return concept.id


def hindsight_item(concept: OKFConcept, content: str) -> Dict[str, Any]:
    """The retain item for a concept, its content as hindsight_content
    gives it.

    `context` tells Hindsight's extraction what kind of note the text is.
    `timestamp` is when the knowledge was written (`generated.at`), so a
    fact's date is not the time it happened to be synced; it is sent only
    when it is a valid OKF timestamp, since Hindsight rejects the whole
    retain over one it can't parse. Neither is in the content hash, so
    adding them didn't resync every node at once: the title is part of the
    content and `generated.at` changes whenever the content does. A change
    of type alone reaches the context with the node's next content change."""
    item: Dict[str, Any] = {
        "content": content,
        "context": f"{concept.type} note: {concept.title}",
        "tags": hindsight_tags(concept),
        "importance": 5,
        # Provenance back to the source kyo node. Without this, a recalled
        # memory is just text with nothing to connect it back to the node it
        # came from, so materialize_from_hindsight cannot tell a resync of an
        # existing node from a brand new one and would create a duplicate on
        # every call instead of touching the original.
        "document_id": concept.id,
        "metadata": {"okf_id": concept.id, "concept_type": concept.type},
    }
    written = parse_instant(concept.generated.at) if concept.generated else None
    if written is not None:
        item["timestamp"] = written.isoformat()
    return item


# Every call into Hindsight sets this timeout: without one, a slow or
# overloaded backend leaves a request waiting indefinitely rather than
# failing, and every endpoint here touches Hindsight's LLM pipeline in some
# way (extraction, embedding/reranking, reflection, consolidation), so one
# generous timeout covers all of them. It is generous on purpose: prompt
# processing on a large context, especially on a CPU-only backend, can
# legitimately take well over a minute before generation even starts.
LLM_TIMEOUT = 180

# Status polls don't touch the LLM pipeline, so they can fail fast.
STATUS_TIMEOUT = 30

# Documents per page when sync_all --verify lists the bank for orphans.
DOCUMENT_PAGE_SIZE = 100

# How many spent operation ids _hindsight_operation_id skips before it gives
# up on the derived chain and submits under a random id.
MAX_SPENT_OPERATION_IDS = 5

# Reflect is synchronous and agentic: Hindsight runs several tool-calling
# LLM turns while this request stays open, each turn on a growing context.
# On a small local model a whole reflect can take many minutes (a 2B model
# on an Intel iGPU took about 14 minutes), so LLM_TIMEOUT would abandon a
# reflect that is still making progress. KYO_REFLECT_TIMEOUT (seconds)
# overrides the default; keep it above the server's own reflect limit
# (Hindsight's HINDSIGHT_API_REFLECT_WALL_TIMEOUT) so the server reports its
# timeout instead of the client giving up first.
DEFAULT_REFLECT_TIMEOUT = 1200.0


def reflect_timeout() -> float:
    """Seconds to wait for a reflect: KYO_REFLECT_TIMEOUT, else the default.

    Read at call time, like KYO_DB_PATH, so a changed environment takes
    effect without re-importing. A non-numeric or non-positive value is
    ignored with a warning rather than failing the reflect.
    """
    raw = os.environ.get("KYO_REFLECT_TIMEOUT")
    if not raw:
        return DEFAULT_REFLECT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value <= 0:
        logger.warning(
            f"Ignoring KYO_REFLECT_TIMEOUT={raw!r}: expected a positive number "
            f"of seconds; using {DEFAULT_REFLECT_TIMEOUT:g}"
        )
        return DEFAULT_REFLECT_TIMEOUT
    return value


# Cap on concurrent Hindsight requests during a bulk sync. Retains are
# submitted with async=true, so each request only enqueues work; the cap
# just keeps a large catalogue from opening hundreds of sockets at once.
HINDSIGHT_CONCURRENCY = 8

HINDSIGHT_NOT_CONFIGURED = (
    "Hindsight isn't configured: set HINDSIGHT_API_BASE_URL to the Hindsight "
    "API (such as http://localhost:8888) to use it"
)

MNEMOSYNE_NOT_INSTALLED = (
    "Mnemosyne isn't installed: install the optional extra "
    "`kyo-mcp[mnemosyne]` (or `uvx --with mnemosyne-memory kyo-mcp`) to use it"
)

# Per-coroutine error sink used by sync_all_concepts so concurrent sync tasks
# never clobber each other's error messages on a shared BridgeLayer instance.
_task_errors: contextvars.ContextVar[Optional[List[str]]] = contextvars.ContextVar(
    "_task_errors", default=None
)


def mnemosyne_available() -> bool:
    """Whether the optional `mnemosyne-memory` package is importable."""
    if "mnemosyne" in sys.modules:
        return sys.modules["mnemosyne"] is not None
    return importlib.util.find_spec("mnemosyne") is not None


def hindsight_configured() -> bool:
    """Whether Hindsight is in use: HINDSIGHT_API_BASE_URL is set. Kyo is
    complete without it; the Hindsight tools are an add-on."""
    return bool(os.environ.get("HINDSIGHT_API_BASE_URL", "").strip())


# How long the one-off /health probe may take. Short: it only has to tell
# Hindsight from whatever else answers on that port.
HEALTH_TIMEOUT = 10.0

# Hindsight base URLs that have answered /health like Hindsight, so each
# process checks a URL once, not before every request.
_verified_hindsight_urls: set[str] = set()


class HindsightUnreachable(RuntimeError):
    """HINDSIGHT_API_BASE_URL is set, but nothing that looks like Hindsight
    answers there."""


async def probe_hindsight(url: str, headers: Dict[str, str]) -> Optional[str]:
    """Check that `url` serves the Hindsight API: GET /health must answer
    with a JSON object that has a `status`. Returns None if it does, else
    a message naming the URL and what answered instead.

    Without this, pointing HINDSIGHT_API_BASE_URL at another service (on
    taizo, port 8888 is Resilio Sync's web UI) gave errors like `400 -
    invalid request`, which read as a bug in Kyo's payload. Sent with
    `client.send`, not `client.request`, so tests that mock the API's
    requests in order never see it."""
    hint = "check HINDSIGHT_API_BASE_URL"
    try:
        async with httpx.AsyncClient() as client:
            request = client.build_request(
                "GET", f"{url}/health", headers=headers, timeout=HEALTH_TIMEOUT
            )
            response = await client.send(request)
    except httpx.HTTPError as e:
        return f"Can't reach Hindsight at {url} ({type(e).__name__}: {e}); {hint}"
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or "status" not in data:
        kind = response.headers.get("content-type", "unknown content type")
        return (
            f"{url} doesn't look like a Hindsight API: GET /health answered "
            f"{response.status_code} ({kind}) without a JSON status; {hint}"
        )
    if data["status"] != "healthy":
        logger.warning(f"Hindsight at {url} reports status {data['status']!r}")
    return None


class HindsightNotConfigured(RuntimeError):
    """A Hindsight call was made with no HINDSIGHT_API_BASE_URL set."""

    def __init__(self, message: str = HINDSIGHT_NOT_CONFIGURED) -> None:
        super().__init__(message)


class BridgeLayer:
    """Bridge layer connecting OKF v0.3 to external memory systems.

    This class provides methods to sync OKF concepts to:
    - Mnemosyne (spaced repetition)
    - Hindsight (fact extraction, reflection, consolidation)

    Every Hindsight call is made with httpx.AsyncClient, and Mnemosyne's
    synchronous remember() runs in a worker thread, so a slow memory
    system never blocks the MCP server's event loop (over streamable-http,
    a blocking call here would stall every connected client).

    Attributes:
        db_path: Path to the SQLite database
        hindsight_url: URL for Hindsight API (default: $HINDSIGHT_API_BASE_URL);
            None when unset, and then Hindsight is not used at all
        hindsight_namespace / hindsight_bank: where memories are stored
            (default: $HINDSIGHT_NAMESPACE or "default", $HINDSIGHT_BANK or "kyo")
        last_error: description of the most recent failure, for callers
            that need to report why a method returned False/empty
    """

    def __init__(
        self,
        db_path: Optional[Path] = None,
        hindsight_url: Optional[str] = None,
        hindsight_api_key: Optional[str] = None,
        hindsight_namespace: Optional[str] = None,
        hindsight_bank: Optional[str] = None,
    ):
        """Initialize the bridge layer.

        Args:
            db_path: Path to the SQLite database. Defaults to None, which
                database.py resolves to its configured default. Pass it by
                keyword to every database call: query_catalog's first
                positional parameter is type_filter, not db_path.
            hindsight_url: URL for Hindsight API. Defaults to the
                HINDSIGHT_API_BASE_URL env var. With neither, Hindsight is
                off: its calls fail with HindsightNotConfigured, and full
                syncs and deletes leave it out.
            hindsight_api_key: Bearer token for a hosted Hindsight instance
                (e.g. Hindsight Cloud) that requires authentication.
                Defaults to the HINDSIGHT_API_KEY env var, then None. A
                self-hosted Hindsight has no auth of its own, so when this
                is None, no Authorization header is sent at all.
            hindsight_namespace: Hindsight namespace. Defaults to the
                HINDSIGHT_NAMESPACE env var, then "default".
            hindsight_bank: Hindsight memory bank. Defaults to the
                HINDSIGHT_BANK env var, then "kyo".
        """
        self.db_path = db_path
        self.hindsight_url: Optional[str] = (
            hindsight_url or os.environ.get("HINDSIGHT_API_BASE_URL", "")
        ).strip().rstrip("/") or None
        self.hindsight_api_key = hindsight_api_key or os.environ.get(
            "HINDSIGHT_API_KEY"
        )
        self.hindsight_namespace = hindsight_namespace or os.environ.get(
            "HINDSIGHT_NAMESPACE", "default"
        )
        self.hindsight_bank = hindsight_bank or os.environ.get("HINDSIGHT_BANK", "kyo")
        self.last_error: Optional[str] = None
        # Shared client for bulk operations (see sync_all_concepts), so
        # they reuse one connection instead of opening one per request.
        self._client: Optional[httpx.AsyncClient] = None

    def _hindsight_headers(self) -> Dict[str, str]:
        """Auth header for a hosted Hindsight instance. Hindsight Cloud
        requires `Authorization: Bearer <key>`; self-hosted Hindsight
        declares no security scheme at all, so when no key is configured
        this returns an empty dict and no Authorization header is sent."""
        if self.hindsight_api_key:
            return {"Authorization": f"Bearer {self.hindsight_api_key}"}
        return {}

    @property
    def hindsight_enabled(self) -> bool:
        return self.hindsight_url is not None

    def _bank_url(self, path: str) -> str:
        if self.hindsight_url is None:
            raise HindsightNotConfigured()
        return (
            f"{self.hindsight_url}/v1/{self.hindsight_namespace}"
            f"/banks/{self.hindsight_bank}/{path}"
        )

    async def _hindsight_request(
        self,
        method: str,
        path: str,
        json: Optional[Dict[str, Any]] = None,
        timeout: float = LLM_TIMEOUT,
    ) -> httpx.Response:
        url = self._bank_url(path)
        await self._ensure_hindsight()
        kwargs = {
            "json": json,
            "headers": self._hindsight_headers(),
            "timeout": timeout,
        }
        if self._client is not None:
            return await self._client.request(method, url, **kwargs)
        async with httpx.AsyncClient() as client:
            return await client.request(method, url, **kwargs)

    async def _ensure_hindsight(self) -> None:
        """Probe the configured URL once per process (see probe_hindsight)
        and raise HindsightUnreachable if it isn't Hindsight. A failure
        isn't remembered, so the next call checks again."""
        url = self.hindsight_url
        if url is None or url in _verified_hindsight_urls:
            return
        problem = await probe_hindsight(url, self._hindsight_headers())
        if problem:
            raise HindsightUnreachable(problem)
        _verified_hindsight_urls.add(url)

    async def _gather_limited(self, coros: List[Any]) -> List[Any]:
        """Run coroutines concurrently, at most HINDSIGHT_CONCURRENCY at once."""
        semaphore = asyncio.Semaphore(HINDSIGHT_CONCURRENCY)

        async def limited(coro: Any) -> Any:
            async with semaphore:
                return await coro

        return await asyncio.gather(*(limited(c) for c in coros))

    def _fail(self, message: str) -> None:
        self.last_error = message
        sink = _task_errors.get()
        if sink is not None:
            sink.append(message)
        logger.error(message)

    async def sync_concept_to_mnemosyne(
        self, concept: OKFConcept, body: Optional[str] = None
    ) -> bool:
        """Sync an OKF concept to Mnemosyne for spaced repetition.

        Retired concepts (deprecated or unknown status, §5.4) are removed from
        Mnemosyne if previously synced and otherwise skipped, so retired
        knowledge is not drilled in spaced repetition.

        Args:
            concept: The OKF concept to sync
            body: its markdown body; read from the catalogue when omitted

        Returns:
            True if sync was successful, False otherwise
        """
        try:
            node_id = _node_id(concept)
            if not is_current_status(concept.status):
                previous_id = get_mnemosyne_memory_id(node_id, db_path=self.db_path)
                if not previous_id:
                    return True
                try:
                    from mnemosyne import forget
                except ImportError:
                    self._fail(MNEMOSYNE_NOT_INSTALLED)
                    return False
                await asyncio.to_thread(forget, previous_id)
                set_mnemosyne_memory_id(node_id, None, db_path=self.db_path)
                set_sync_hash(node_id, "mnemosyne", None, db_path=self.db_path)
                logger.info(f"Removed retired concept {node_id} from Mnemosyne")
                return True

            if body is None:
                row = get_concept_by_id(node_id, db_path=self.db_path) or {}
                body = row.get("body_text")
            # mnemosyne.remember()'s first argument must be a plain string:
            # it calls content.encode() internally, so passing a
            # structured dict here raises an AttributeError. Structured
            # fields belong in the separate `metadata` parameter.
            content = mnemosyne_content(concept, body)

            # Skip if this exact content was already synced, rather than
            # storing a duplicate memory on every sync_all call.
            metadata = {
                "okf_id": node_id,
                "concept_type": concept.type,
                "tags": concept.tags or [],
                # OKFConcept has no created_at field; generated.at is
                # the actual ISO 8601 timestamp field, already a string.
                "created_at": concept.generated.at if concept.generated else None,
            }
            new_hash = _content_hash(json.dumps([content, metadata], sort_keys=True))
            synced_hash = get_sync_hash(node_id, "mnemosyne", db_path=self.db_path)
            if synced_hash == _content_hash(content):
                # Synced by 0.3.13 or older, which hashed the content alone.
                # Storing it again would replace every memory on upgrading.
                set_sync_hash(node_id, "mnemosyne", new_hash, db_path=self.db_path)
                synced_hash = new_hash
            if synced_hash == new_hash:
                logger.info(f"Skipping {node_id}: unchanged since last Mnemosyne sync")
                return True

            # Imported only once there is something to sync: the import
            # alone takes ~0.6s, which an unchanged concept shouldn't pay.
            try:
                from mnemosyne import forget, remember
            except ImportError:
                self._fail(MNEMOSYNE_NOT_INSTALLED)
                return False

            # remember() is synchronous and may do disk or model work, so
            # it runs in a worker thread to keep the event loop free.
            memory_id = await asyncio.to_thread(
                remember,
                content,
                metadata=metadata,
            )
            # The node's content changed, so its previous memory is stale;
            # forgetting it keeps one memory per node instead of one per
            # edit.
            previous_id = get_mnemosyne_memory_id(node_id, db_path=self.db_path)
            if previous_id and previous_id != memory_id:
                await asyncio.to_thread(forget, previous_id)
            set_mnemosyne_memory_id(node_id, memory_id, db_path=self.db_path)
            set_sync_hash(node_id, "mnemosyne", new_hash, db_path=self.db_path)
            logger.info(f"Synced concept {node_id} to Mnemosyne")
            return True

        except Exception as e:
            self._fail(f"Failed to sync concept {concept.id} to Mnemosyne: {e}")
            return False

    async def _operation_status(self, operation_id: str) -> Optional[str]:
        """Hindsight's status for an operation id ("pending", "completed",
        "failed", ...), or None when Hindsight doesn't know the id or the
        check itself failed."""
        try:
            response = await self._hindsight_request(
                "GET", f"operations/{operation_id}", timeout=STATUS_TIMEOUT
            )
        except Exception as e:
            logger.warning(f"Checking Hindsight operation {operation_id}: {e}")
            return None
        if response.status_code != 200:
            return None
        status = response.json().get("status")
        return status if isinstance(status, str) else None

    async def _document_holds(self, node_id: str, content_hash: str) -> Optional[bool]:
        """Whether Hindsight's document for this node holds exactly this
        content: True, False (no document, or a different version of it),
        or None when the check itself failed.

        Hindsight's document content_hash is the same sha256 kyo's
        _content_hash takes of the retained text. Comparing it, not just
        the document's existence, matters because a replayed id can come
        back completed while the document holds another version: content
        A synced, then B (replacing the document), then back to A replays
        A's old operation and retains nothing. A document that reports no
        hash at all is taken at its word."""
        try:
            response = await self._hindsight_request(
                "GET", f"documents/{node_id}", timeout=STATUS_TIMEOUT
            )
        except Exception as e:
            logger.warning(f"Checking Hindsight document {node_id}: {e}")
            return None
        if response.status_code == 404:
            return False
        if response.status_code != 200:
            return None
        held = response.json().get("content_hash")
        return not held or held == content_hash

    async def _hindsight_operation_id(
        self, node_id: str, new_hash: str
    ) -> tuple[str, bool]:
        """The operation id to submit this content under, and whether that
        content is in fact already in Hindsight.

        The id is derived from the node and content hash so that a resubmit
        after a lost acknowledgement replays the same operation. But
        Hindsight replays a known id no matter what has happened since: a
        completed operation whose document was later deleted (a cleanup, a
        delete_concept, a migration) is reported completed again and
        retains nothing. So a derived id is checked before it is used:
          - unknown, pending or processing: use it (a fresh submit, or a
            replay of work still in flight);
          - completed and the node's document holds this content:
            nothing to submit;
          - completed with the document missing or holding another
            version, failed or cancelled: the id is
            spent, so it is recorded as failed and the next one in the
            chain (seeded after it) is tried.
        If a check itself fails, the derived id is used as before.
        """
        for _ in range(MAX_SPENT_OPERATION_IDS):
            seed = f"kyo-hindsight:{node_id}:{new_hash}"
            failed = get_failed_hindsight_operation(node_id, db_path=self.db_path)
            if failed:
                seed += f":after:{failed}"
            operation_id = str(uuid.uuid5(uuid.NAMESPACE_URL, seed))
            status = await self._operation_status(operation_id)
            if status == "completed":
                holds = await self._document_holds(node_id, new_hash)
                if holds is None:
                    return operation_id, False
                if holds:
                    return operation_id, True
            elif status not in ("failed", "cancelled"):
                return operation_id, False
            logger.info(
                f"Hindsight operation {operation_id} for {node_id} is spent "
                f"({status}{', document missing or another version' if status == 'completed' else ''}); "
                "deriving the next id"
            )
            fail_hindsight_operation(node_id, operation_id, db_path=self.db_path)
        # A chain this long means something else is wrong; a random id
        # still gets the content in.
        return str(uuid.uuid4()), False

    async def sync_concept_to_hindsight(
        self, concept: OKFConcept, body: Optional[str] = None
    ) -> bool:
        """Submit an OKF concept to Hindsight for fact extraction.

        Submits with Hindsight's `async=true` retain mode, which returns as
        soon as the work is enqueued. A synchronous retain blocks on the
        full extraction pipeline, which on a slow or CPU-bound backend
        takes far longer than LLM_TIMEOUT, so it was reliably reported as
        failed regardless of whether Hindsight eventually finished it.
        The client-supplied `operation_id` makes resubmission idempotent,
        and check_hindsight_operation polls it for completion.

        Args:
            concept: The OKF concept to sync
            body: its markdown body; read from the catalogue when omitted

        Returns:
            True if the submission was accepted (queued or already
            in-flight/complete), False if the submission itself failed.
            This does NOT mean extraction has finished; call
            check_hindsight_operation to find out when it has.
        """
        try:
            node_id = _node_id(concept)
            if body is None:
                row = get_concept_by_id(node_id, db_path=self.db_path) or {}
                body = row.get("body_text")
            content = hindsight_content(concept, body)

            # Skip if this exact content was already synced (see the
            # matching check in sync_concept_to_mnemosyne for why).
            new_hash = _content_hash(content)
            if get_sync_hash(node_id, "hindsight", db_path=self.db_path) == new_hash:
                logger.info(f"Skipping {node_id}: unchanged since last Hindsight sync")
                return True

            # Skip if there's already an in-flight submission for this exact
            # content, so retries before the first one resolves don't
            # duplicate the work.
            existing = get_hindsight_operation(node_id, db_path=self.db_path)
            if existing and existing[1] == new_hash:
                logger.info(
                    f"Skipping {node_id}: operation {existing[0]} already "
                    "in flight for this content; use check_hindsight_operation"
                )
                return True

            # Deterministic, not random: resubmitting the same content for
            # the same node after a lost/ambiguous response reuses the same
            # id, which Hindsight treats as "return the existing
            # operation". Reusing an id against different content gets
            # HTTP 409 instead, which is why this is derived from new_hash
            # rather than node_id alone. Hindsight replays a known id
            # even when that operation failed, or completed and its
            # document was deleted since, so a spent id is skipped for the
            # next one in its chain (see _hindsight_operation_id).
            operation_id, already = await self._hindsight_operation_id(
                node_id, new_hash
            )
            if already:
                set_sync_hash(node_id, "hindsight", new_hash, db_path=self.db_path)
                logger.info(
                    f"Skipping {node_id}: operation {operation_id} already "
                    "completed and its document is in Hindsight"
                )
                return True

            item = hindsight_item(concept, content)
            response = await self._hindsight_request(
                "POST",
                "memories",
                json={"items": [item], "async": True, "operation_id": operation_id},
            )

            if response.status_code in [200, 201]:
                set_hindsight_operation(
                    node_id, operation_id, new_hash, db_path=self.db_path
                )
                logger.info(
                    f"Queued concept {node_id} to Hindsight as operation {operation_id}"
                )
                return True
            self._fail(f"Hindsight API error: {response.status_code} - {response.text}")
            return False

        except Exception as e:
            self._fail(f"Failed to submit concept {concept.id} to Hindsight: {e}")
            return False

    async def delete_concept_from_memory_systems(self, node_id: str) -> Dict[str, str]:
        """Remove what a node synced to Hindsight and Mnemosyne, so a
        deleted node can't be recalled or materialized back into the
        catalogue.

        Hindsight: any in-flight retain is cancelled, then the node's
        document (document_id is the node id) is deleted along with every
        fact extracted from it. Mnemosyne: the node's tracked memory is
        forgotten.

        Returns a status per system: "deleted", "not_found" (nothing
        there to delete), "not_synced" (Hindsight only: the node never
        reached it, so it isn't contacted), "not_configured" (Hindsight
        only: HINDSIGHT_API_BASE_URL is unset and nothing records the node
        reaching Hindsight), "untracked" (Mnemosyne only: synced before
        memory ids were recorded, so it can't be found), or "error" with
        last_error set. Local state is left untouched either way.

        A node recorded as synced to Hindsight while Hindsight isn't
        configured is an error: its memories can't be removed, so it is
        kept unless deleted locally only.

        Works for a node that's already gone from the catalogue too: what
        its row tracked is then read from its tombstone (pending_deletions).
        """
        result = {"hindsight": "error", "mnemosyne": "error"}
        tombstone = get_pending_deletion(node_id, db_path=self.db_path) or {}
        holds = holds_hindsight_copy(node_id, db_path=self.db_path)
        if holds is False:
            result["hindsight"] = "not_synced"
        elif not self.hindsight_enabled:
            if holds:
                self._fail(
                    f"{node_id} was synced to Hindsight, but "
                    "HINDSIGHT_API_BASE_URL isn't set, so its memories there "
                    "can't be removed"
                )
            else:
                result["hindsight"] = "not_configured"
        else:
            await self._delete_from_hindsight(node_id, tombstone, result)

        memory_id = get_mnemosyne_memory_id(
            node_id, db_path=self.db_path
        ) or tombstone.get("mnemosyne_memory_id")
        if not memory_id:
            result["mnemosyne"] = "untracked"
            return result
        try:
            try:
                from mnemosyne import forget
            except ImportError:
                self._fail(
                    f"{node_id} was synced to Mnemosyne, but mnemosyne-memory "
                    "isn't installed, so its memory there can't be removed"
                )
                return result

            forgotten = await asyncio.to_thread(forget, memory_id)
            result["mnemosyne"] = "deleted" if forgotten else "not_found"
        except Exception as e:
            self._fail(f"Failed to delete {node_id} from Mnemosyne: {e}")
        return result

    async def _delete_from_hindsight(
        self, node_id: str, tombstone: Dict[str, Any], result: Dict[str, str]
    ) -> None:
        """Cancel the node's in-flight retain, then delete its document;
        sets result["hindsight"], or last_error on failure."""
        try:
            pending = get_hindsight_operation(node_id, db_path=self.db_path)
            operation = (
                pending[0] if pending else tombstone.get("hindsight_operation_id")
            )
            if operation:
                response = await self._hindsight_request(
                    "DELETE", f"operations/{operation}", timeout=STATUS_TIMEOUT
                )
                # 404: unknown operation. 409: no longer pending (it
                # completed or failed), so there's nothing left to cancel.
                # Either way the retain isn't running, which is all the
                # cancel is for, so carry on and delete the document.
                if response.status_code not in (200, 404, 409):
                    raise RuntimeError(
                        f"cancelling operation {operation}: "
                        f"HTTP {response.status_code} - {response.text}"
                    )
            response = await self._hindsight_request(
                "DELETE", f"documents/{node_id}", timeout=STATUS_TIMEOUT
            )
            if response.status_code == 200:
                result["hindsight"] = "deleted"
            elif response.status_code == 404:
                result["hindsight"] = "not_found"
            else:
                raise RuntimeError(f"HTTP {response.status_code} - {response.text}")
        except Exception as e:
            self._fail(f"Failed to delete {node_id} from Hindsight: {e}")

    async def check_hindsight_operation(self, node_id: str) -> Dict[str, Any]:
        """Poll the status of a node's in-flight Hindsight sync operation.

        Returns a dict with at least a "state" key:
          - "no_operation": nothing pending (never submitted, or the last
            submission already completed/failed and was cleared).
          - "pending" / "processing": still queued or running in Hindsight.
          - "completed": extraction finished; hindsight_synced_hash has
            been promoted so a future sync_concept_to_hindsight call with
            the same content will skip as already-synced.
          - "failed" / "cancelled": extraction did not succeed; the pending
            operation has been cleared and recorded as failed, so a fresh
            sync_concept_to_hindsight call will submit a new attempt under
            a new operation_id. "error" holds Hindsight's own
            error_message when present.
          - "not_found": Hindsight has no record of this operation_id (e.g.
            it was deleted server-side); cleared locally for the same
            reason as failed/cancelled.
          - "error": the status check itself failed (network error, bad
            response); the pending operation is left untouched so a later
            check can retry.
        """
        pending = get_hindsight_operation(node_id, db_path=self.db_path)
        if not pending:
            return {"state": "no_operation"}
        operation_id, pending_hash = pending

        try:
            response = await self._hindsight_request(
                "GET", f"operations/{operation_id}", timeout=STATUS_TIMEOUT
            )
            if response.status_code != 200:
                return {
                    "state": "error",
                    "error": f"HTTP {response.status_code}: {response.text}",
                }
            body = response.json()
            status = body.get("status")

            if (
                status == "completed"
                and await self._document_holds(node_id, pending_hash) is False
            ):
                # A replayed id (see _hindsight_operation_id) reports the
                # old completion without retaining anything, so completed
                # only counts once the node's document really holds this
                # content.
                fail_hindsight_operation(node_id, operation_id, db_path=self.db_path)
                logger.warning(
                    f"Hindsight operation {operation_id} for {node_id} completed "
                    "but its document is missing or holds another version; it will be "
                    "resubmitted under a new id"
                )
                return {
                    "state": "failed",
                    "operation_id": operation_id,
                    "error": "operation completed but this node's document is missing "
                    "or holds another version; resubmit to retain it under a new "
                    "operation id",
                }
            if status == "completed":
                set_sync_hash(node_id, "hindsight", pending_hash, db_path=self.db_path)
                clear_hindsight_operation(node_id, db_path=self.db_path)
                logger.info(
                    f"Hindsight operation {operation_id} for {node_id} completed"
                )
                return {"state": "completed", "operation_id": operation_id}

            if status in ("failed", "cancelled"):
                fail_hindsight_operation(node_id, operation_id, db_path=self.db_path)
            elif status == "not_found":
                clear_hindsight_operation(node_id, db_path=self.db_path)
            if status in ("failed", "cancelled", "not_found"):
                logger.warning(
                    f"Hindsight operation {operation_id} for {node_id}: {status}"
                )
                return {
                    "state": status,
                    "operation_id": operation_id,
                    "error": body.get("error_message"),
                }

            # pending / processing: leave tracking state as-is
            return {"state": status, "operation_id": operation_id}

        except Exception as e:
            logger.error(f"Failed to check Hindsight operation {operation_id}: {e}")
            return {"state": "error", "error": str(e)}

    async def recall_from_hindsight(
        self, query: str, top_k: int = 5, current_only: bool = True
    ) -> List[Dict[str, Any]]:
        """Recall memories from Hindsight using semantic search.

        Args:
            query: Search query
            top_k: Number of results to return
            current_only: leave out memories of nodes that are not current
                knowledge (tagged NOT_CURRENT_TAG). Untagged memories, such
                as those of nodes synced before the tag existed, are kept.

        Returns:
            List of matching memories
        """
        request: Dict[str, Any] = {"query": query, "top_k": top_k}
        if current_only:
            # any_strict matches only memories carrying the tag, so the
            # negation keeps untagged ones.
            request["tag_groups"] = [
                {"not": {"tags": [NOT_CURRENT_TAG], "match": "any_strict"}}
            ]
        try:
            response = await self._hindsight_request(
                "POST", "memories/recall", json=request
            )

            if response.status_code == 200:
                data = response.json()
                results = data.get("results", data.get("memories", []))
                # Defensive truncation. As of hindsight-api 0.9.x, this
                # endpoint's `top_k` is silently ignored server-side: it
                # returns every memory in the bank instead of the requested
                # count, correctly ranked by score but never sliced.
                # Ranking itself is fine, so slicing here is sufficient;
                # the real fix belongs upstream in hindsight-api.
                return results[:top_k]
            self._fail(f"Hindsight API error: {response.status_code} - {response.text}")
            return []

        except Exception as e:
            self._fail(f"Failed to recall from Hindsight: {e}")
            return []

    async def materialize_from_hindsight(
        self, query: str, top_k: int = 10
    ) -> Dict[str, int]:
        """Pull memories back from Hindsight into the local kyo catalogue.

        recall_from_hindsight alone is a dead end: it hands back text for
        one turn and nothing more, so a concept that was synced out to
        Hindsight and then dropped locally could never be worked with
        again as a kyo node. This closes that loop.

        A recalled memory carrying an `okf_id` in its metadata (set by
        sync_concept_to_hindsight) maps back to the kyo node it was
        synced from. If that node still exists locally, it is "touched":
        its updated_at is bumped via touch_concept (index only), with
        content left untouched, so it re-enters the actively-used working
        set instead of only existing as one-off recalled text.
        Memories with no resolvable okf_id (native Hindsight memories, or
        ones synced before this provenance tracking existed) are
        materialized as new concepts instead, deterministically id'd from
        the Hindsight memory's own id. Recalling the same memory again
        then hits that same id and is treated as a touch too, not a
        second create.

        Returns counts: recalled (total memories found), touched
        (existing concepts refreshed), created (new concepts
        materialized).
        """
        results = await self.recall_from_hindsight(query, top_k)
        stats = {"recalled": len(results), "touched": 0, "created": 0}
        if self.last_error:
            return stats

        for result in results:
            text = result.get("text") or result.get("content") or ""
            if not text:
                continue

            metadata = result.get("metadata") or {}
            okf_id = metadata.get("okf_id") or result.get("document_id")

            if okf_id and get_concept_by_id(okf_id, db_path=self.db_path):
                touch_concept(okf_id, db_path=self.db_path)
                stats["touched"] += 1
                continue

            memory_id = str(result.get("id") or _content_hash(text))
            new_id = f"kyo-recall-{memory_id[:12]}"
            if not is_valid_kyo_id(new_id):
                # Hindsight's ids are UUIDs; anything else is hashed, so
                # the id stays stable across recalls and valid on disk.
                new_id = f"kyo-recall-{_content_hash(memory_id)[:12]}"

            # Already materialized by an earlier call (same Hindsight
            # memory id, deterministic new_id): touch it rather than
            # recreating it, same as the okf_id branch above.
            if get_concept_by_id(new_id, db_path=self.db_path):
                touch_concept(new_id, db_path=self.db_path)
                stats["touched"] += 1
                continue

            # A memory Kyo synced carries Kyo's own "<type> note: <title>"
            # context, the same for every fact of that note, so it would
            # title them all alike; only a native memory's context is used.
            from_kyo = bool(metadata.get("okf_id"))
            title = (not from_kyo and result.get("context")) or text[:80]
            concept_dict = {
                "id": new_id,
                "type": "concept",
                "title": title,
                "description": text,
                "tags": [
                    *(
                        t
                        for t in result.get("tags") or []
                        if not str(t).startswith(KYO_TAG_PREFIX)
                    ),
                    "source:hindsight-recall",
                ],
                "status": "stable",
                "generated": {"by": GENERATOR, "at": now_iso()},
                # §5.1: a source is a resource a consumer can follow or a
                # scope; a URI names the Hindsight memory it came from.
                "sources": [
                    {
                        "id": "hindsight",
                        "resource": f"hindsight:{self.hindsight_bank}/{memory_id}",
                    }
                ],
            }
            # A file write under the store's cross-process lock: off the
            # event loop, like Mnemosyne's calls.
            await asyncio.to_thread(
                store.save_concept, concept_dict, text, db_path=self.db_path
            )
            stats["created"] += 1

        return stats

    async def trigger_reflection(self, query: str) -> Dict[str, Any]:
        """Trigger reflection in Hindsight.

        Args:
            query: Reflection query

        Returns:
            Reflection results
        """
        try:
            # Hindsight's ReflectRequest has no "mode" field (confirmed
            # against its OpenAPI schema); a stray one used to be sent
            # here, harmless only because FastAPI silently drops unknown
            # request fields rather than rejecting them.
            response = await self._hindsight_request(
                "POST", "reflect", json={"query": query}, timeout=reflect_timeout()
            )

            if response.status_code == 200:
                return response.json()
            self._fail(f"Hindsight API error: {response.status_code} - {response.text}")
            return {}

        except Exception as e:
            self._fail(f"Failed to trigger reflection: {e}")
            return {}

    async def trigger_consolidation(self) -> bool:
        """Trigger consolidation in Hindsight.

        Returns:
            True if consolidation was triggered successfully
        """
        try:
            response = await self._hindsight_request(
                "POST", "consolidate", json={"mode": "full"}
            )

            if response.status_code in [200, 202]:
                logger.info("Consolidation triggered successfully")
                return True
            self._fail(f"Hindsight API error: {response.status_code} - {response.text}")
            return False

        except Exception as e:
            self._fail(f"Failed to trigger consolidation: {e}")
            return False

    async def process_pending_deletions(self) -> Dict[str, int]:
        """Remove the synced memories of concepts that left the catalogue
        without the delete tool (a deleted, moved, or replaced file; see
        kyo_mcp/store.py). A tombstone is cleared once both systems report
        its memories gone; a failure is recorded and retried next time.

        Returns counts: completed, failed.
        """
        stats = {"completed": 0, "failed": 0}
        for tombstone in list_pending_deletions(db_path=self.db_path):
            node_id = tombstone["node_id"]
            self.last_error = None
            await self.delete_concept_from_memory_systems(node_id)
            if self.last_error:
                record_pending_deletion_failure(
                    node_id, self.last_error, db_path=self.db_path
                )
                stats["failed"] += 1
            else:
                clear_pending_deletion(node_id, db_path=self.db_path)
                stats["completed"] += 1
        if stats["failed"]:
            self.last_error = (
                f"{stats['failed']} pending memory deletion(s) failed; "
                "they will be retried on the next sync"
            )
        return stats

    async def _verify_hindsight_documents(
        self, concepts: List[OKFConcept], stats: Dict[str, int]
    ) -> None:
        """For each node recorded as synced with nothing in flight, check
        that Hindsight's document holds the recorded content; clear the
        record of any that doesn't, so the sync that follows resubmits it."""
        recorded = [
            (c.id, h)
            for c in concepts
            if c.id
            and (h := get_sync_hash(c.id, "hindsight", db_path=self.db_path))
            and not get_hindsight_operation(c.id, db_path=self.db_path)
        ]
        held = await self._gather_limited(
            [self._document_holds(node_id, h) for node_id, h in recorded]
        )
        for (node_id, _), holds in zip(recorded, held, strict=True):
            if holds is None:
                stats["hindsight_unverified"] += 1
            elif holds:
                stats["hindsight_verified"] += 1
            else:
                stats["hindsight_stale"] += 1
                set_sync_hash(node_id, "hindsight", None, db_path=self.db_path)
                logger.warning(
                    f"{node_id}: its Hindsight document is missing or holds "
                    "another version; resubmitting"
                )

    async def _list_hindsight_documents(self) -> Optional[List[str]]:
        """The ids of every document in the bank, read page by page; None
        when the listing fails."""
        ids: List[str] = []
        offset = 0
        try:
            while True:
                response = await self._hindsight_request(
                    "GET",
                    f"documents?limit={DOCUMENT_PAGE_SIZE}&offset={offset}",
                    timeout=STATUS_TIMEOUT,
                )
                if response.status_code != 200:
                    logger.warning(
                        f"Listing Hindsight documents: {response.status_code} "
                        f"{response.text}"
                    )
                    return None
                page = response.json()
                items = page.get("items") or []
                ids += [str(item["id"]) for item in items if item.get("id")]
                offset += len(items)
                if not items or offset >= int(page.get("total") or 0):
                    return ids
        except Exception as e:
            logger.warning(f"Listing Hindsight documents: {e}")
            return None

    async def _find_hindsight_orphans(
        self, concepts: List[OKFConcept], stats: Dict[str, Any]
    ) -> None:
        """Record the bank's documents that no node owns. A node owns the
        document named by its id; a node deleted from the catalogue keeps
        its document until process_pending_deletions removes it. Anything
        else (documents synced before Kyo sent node ids, or written to the
        bank by another client) is reported, never deleted: the bank may
        hold memories that aren't Kyo's to remove."""
        documents = await self._list_hindsight_documents()
        if documents is None:
            stats["hindsight_orphans"] = None
            stats["hindsight_orphan_ids"] = None
            return
        owned = {c.id for c in concepts}
        owned |= {
            row["node_id"] for row in list_pending_deletions(db_path=self.db_path)
        }
        orphans = sorted(d for d in documents if d not in owned)
        stats["hindsight_orphans"] = len(orphans)
        stats["hindsight_orphan_ids"] = orphans
        if orphans:
            logger.warning(
                f"{len(orphans)} Hindsight document(s) belong to no node: "
                f"{', '.join(orphans)}"
            )

    async def sync_all_concepts(self, verify: bool = False) -> Dict[str, Any]:
        """Sync all concepts from the database to external systems.

        In-flight Hindsight operations are polled first, so any that have
        completed since the last run are recorded as synced and not
        resubmitted.

        An unchanged node is skipped on its stored sync hash alone, without
        asking Hindsight, so a document deleted or replaced on the Hindsight
        side is never noticed. With verify=True each node recorded as synced
        is checked first (one status request per node): if its document is
        missing or holds another version, the record is cleared and the node
        is resubmitted in this same run. A node whose check fails is left
        as recorded and counted as unverified. Verify also lists the bank
        and reports documents that no node owns (see
        _find_hindsight_orphans); it doesn't delete them.

        Without Hindsight configured (no HINDSIGHT_API_BASE_URL) only
        Mnemosyne is synced, `hindsight` is "not_configured", and verify has
        nothing to check.

        Returns:
            Dictionary of counts: total, hindsight ("configured" or
            "not_configured"), mnemosyne_success,
            hindsight_success (queued or already current),
            hindsight_completed (in-flight operations found finished),
            hindsight_verified / hindsight_stale / hindsight_unverified
            (verify only: documents confirmed, found missing or another
            version and resubmitted, or not checkable),
            hindsight_orphans / hindsight_orphan_ids (verify only: the
            bank's documents that no node owns, reported and left in
            place; None when the bank could not be listed), and
            deletions_completed / deletions_failed (memories of concepts
            removed outside the delete tool, see process_pending_deletions)
        """
        hindsight = self.hindsight_enabled
        mnemosyne = mnemosyne_available()
        stats: Dict[str, Any] = {
            "total": 0,
            "hindsight": "configured" if hindsight else "not_configured",
            "mnemosyne": "installed" if mnemosyne else "not_installed",
            "mnemosyne_success": 0,
            "hindsight_success": 0,
            "hindsight_completed": 0,
            "hindsight_verified": 0,
            "hindsight_stale": 0,
            "hindsight_unverified": 0,
            "hindsight_orphans": 0,
            "hindsight_orphan_ids": [],
            "deletions_completed": 0,
            "deletions_failed": 0,
            "errors": [],
        }
        # Check the URL once up front: if it isn't Hindsight, say so once
        # and skip Hindsight, not fail every node with the same message.
        unreachable: Optional[str] = None
        if hindsight:
            try:
                await self._ensure_hindsight()
            except HindsightUnreachable as e:
                unreachable = str(e)
                hindsight = False
                stats["hindsight"] = "unreachable"
                stats["hindsight_error"] = unreachable
                logger.error(unreachable)
        try:
            rows = query_catalog(db_path=self.db_path)
            concepts = [OKFConcept.model_validate(c) for c in rows]
            bodies = [r.get("body_text") or "" for r in rows]
            stats["total"] = len(concepts)

            async with httpx.AsyncClient() as client:
                self._client = client
                try:
                    deletions = await self.process_pending_deletions()
                    stats["deletions_completed"] = deletions["completed"]
                    stats["deletions_failed"] = deletions["failed"]
                    deletion_error = self.last_error
                    self.last_error = None

                    pending = (
                        list_pending_hindsight_operations(db_path=self.db_path)
                        if hindsight
                        else []
                    )
                    checks = await self._gather_limited(
                        [self.check_hindsight_operation(n) for n in pending]
                    )
                    stats["hindsight_completed"] = sum(
                        r["state"] == "completed" for r in checks
                    )
                    if verify and hindsight:
                        await self._verify_hindsight_documents(concepts, stats)
                        await self._find_hindsight_orphans(concepts, stats)

                    # Hindsight submissions are independent network calls,
                    # so they run concurrently. Each coroutine binds its own
                    # ContextVar error sink so concurrent failures never
                    # overwrite one another. Mnemosyne's remember() runs in a
                    # worker thread and isn't known to be thread-safe, so
                    # those calls go one at a time alongside.
                    async def run_mnemosyne(
                        concept: OKFConcept, body: str
                    ) -> tuple[bool, Optional[Dict[str, str]]]:
                        sink: List[str] = []
                        token = _task_errors.set(sink)
                        try:
                            ok = await self.sync_concept_to_mnemosyne(concept, body)
                        finally:
                            _task_errors.reset(token)
                        if ok:
                            return True, None
                        return False, {
                            "node_id": concept.id or "",
                            "system": "mnemosyne",
                            "error": sink[-1] if sink else "Mnemosyne sync failed",
                        }

                    async def run_hindsight(
                        concept: OKFConcept, body: str
                    ) -> tuple[bool, Optional[Dict[str, str]]]:
                        sink: List[str] = []
                        token = _task_errors.set(sink)
                        try:
                            ok = await self.sync_concept_to_hindsight(concept, body)
                        finally:
                            _task_errors.reset(token)
                        if ok:
                            return True, None
                        return False, {
                            "node_id": concept.id or "",
                            "system": "hindsight",
                            "error": sink[-1] if sink else "Hindsight sync failed",
                        }

                    async def mnemosyne_all() -> (
                        List[tuple[bool, Optional[Dict[str, str]]]]
                    ):
                        if not mnemosyne:
                            return []
                        out = []
                        for c, body in zip(concepts, bodies, strict=True):
                            out.append(await run_mnemosyne(c, body))
                        return out

                    mnemosyne_results, hindsight_results = await asyncio.gather(
                        mnemosyne_all(),
                        self._gather_limited(
                            [
                                run_hindsight(c, body)
                                for c, body in zip(concepts, bodies, strict=True)
                            ]
                            if hindsight
                            else []
                        ),
                    )
                    stats["mnemosyne_success"] = sum(ok for ok, _ in mnemosyne_results)
                    stats["hindsight_success"] = sum(ok for ok, _ in hindsight_results)
                    errors = [
                        err
                        for _, err in (*mnemosyne_results, *hindsight_results)
                        if err is not None
                    ]
                    stats["errors"] = errors
                finally:
                    self._client = None

            if stats["errors"]:
                if len(stats["errors"]) == 1:
                    self.last_error = stats["errors"][0]["error"]
                else:
                    ids = ", ".join(
                        f"{e['node_id']} ({e['system']})" for e in stats["errors"][:5]
                    )
                    more = (
                        f" and {len(stats['errors']) - 5} more"
                        if len(stats["errors"]) > 5
                        else ""
                    )
                    self.last_error = (
                        f"{len(stats['errors'])} sync failure(s): {ids}{more}"
                    )
            else:
                # Keep a deletion failure visible if nothing later replaced it.
                self.last_error = deletion_error
            if unreachable:
                self.last_error = "; ".join(
                    filter(None, [unreachable, self.last_error])
                )

            logger.info(
                f"Synced {stats['total']} concepts: {stats['mnemosyne_success']} to "
                f"Mnemosyne, {stats['hindsight_success']} to Hindsight"
            )
            return stats

        except Exception as e:
            self._fail(f"Failed to sync all concepts: {e}")
            return stats
