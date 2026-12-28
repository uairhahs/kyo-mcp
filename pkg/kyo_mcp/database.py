import hashlib
import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import platformdirs
from kyo_mcp.bundle_format import body_sections
from kyo_mcp.common import freshness
from kyo_mcp.okf_schema import OKFConcept, is_current_status, trust_tier

# Explicit override for the default database location. Tests and embedders
# may set this directly; otherwise the path comes from the environment (see
# default_db_path()).
DB_PATH: Optional[Path] = None

# One connection per database file, shared across calls. check_same_thread
# is off because the MCP server may call in from worker threads (see
# bridge.py's asyncio.to_thread use), so writes are serialized by _lock.
_connections: Dict[str, sqlite3.Connection] = {}
_lock = threading.RLock()


def default_db_path() -> Path:
    """Resolve the default database path, checked in this order:
    DB_PATH (module override), $KYO_DB_PATH, $KYO_DATA_DIR/kyo_catalog.db,
    then the platform user data directory."""
    if DB_PATH is not None:
        return Path(DB_PATH)
    if os.environ.get("KYO_DB_PATH"):
        return Path(os.environ["KYO_DB_PATH"])
    data_dir = os.environ.get("KYO_DATA_DIR") or platformdirs.user_data_dir(
        "kyo", "kyo"
    )
    return Path(data_dir) / "kyo_catalog.db"


def _add_columns(cursor: sqlite3.Cursor, columns: List[str]) -> None:
    # SQLite has no ADD COLUMN IF NOT EXISTS, and databases created before
    # PRAGMA user_version tracking may already have some of these columns.
    existing = {
        row[1] for row in cursor.execute("PRAGMA table_info(knowledge_concepts)")
    }
    for column in columns:
        if column not in existing:
            cursor.execute(f"ALTER TABLE knowledge_concepts ADD COLUMN {column} TEXT")


def _migrate_v1(cursor: sqlite3.Cursor) -> None:
    """Base schema: concepts, links, and their indexes."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_concepts (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            title TEXT,
            description TEXT,
            resource TEXT,
            status TEXT DEFAULT 'stable',
            tags TEXT,
            metadata TEXT,
            body_text TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_type ON knowledge_concepts(type)")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_status ON knowledge_concepts(status)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_updated_at ON knowledge_concepts(updated_at)"
    )
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_links (
            source_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            relation_type TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (source_id, target_id, relation_type),
            FOREIGN KEY (source_id) REFERENCES knowledge_concepts(id),
            FOREIGN KEY (target_id) REFERENCES knowledge_concepts(id)
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_link_source ON knowledge_links(source_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_link_target ON knowledge_links(target_id)"
    )


def _migrate_v2(cursor: sqlite3.Cursor) -> None:
    """Content hash last successfully synced to each memory system, so
    bridge.py can skip a resync when nothing has changed. Without it, every
    sync re-ran Hindsight's non-deterministic LLM extraction on unchanged
    concepts, and its text-similarity dedup let near-duplicate facts pile up."""
    _add_columns(cursor, ["hindsight_synced_hash", "mnemosyne_synced_hash"])


def _migrate_v3(cursor: sqlite3.Cursor) -> None:
    """Track an in-flight Hindsight retain submitted with async=true.
    Synchronous retains block on Hindsight's full LLM extraction pipeline
    (observed at 45+ minutes on a CPU-only backend), so sync_to_hindsight
    submits asynchronously and check_hindsight_operation later promotes
    hindsight_pending_hash to hindsight_synced_hash once Hindsight reports
    the operation "completed"."""
    _add_columns(cursor, ["hindsight_operation_id", "hindsight_pending_hash"])


def _migrate_v4(cursor: sqlite3.Cursor) -> None:
    """Full-text search over title, description, tags, and body, kept in
    step with knowledge_concepts by triggers."""
    cursor.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
            title, description, tags, body_text,
            content='knowledge_concepts', content_rowid='rowid',
            tokenize='porter unicode61'
        )
    """)
    cursor.executescript("""
        CREATE TRIGGER IF NOT EXISTS knowledge_fts_ai AFTER INSERT ON knowledge_concepts BEGIN
            INSERT INTO knowledge_fts(rowid, title, description, tags, body_text)
            VALUES (new.rowid, new.title, new.description, new.tags, new.body_text);
        END;
        CREATE TRIGGER IF NOT EXISTS knowledge_fts_ad AFTER DELETE ON knowledge_concepts BEGIN
            INSERT INTO knowledge_fts(knowledge_fts, rowid, title, description, tags, body_text)
            VALUES ('delete', old.rowid, old.title, old.description, old.tags, old.body_text);
        END;
        CREATE TRIGGER IF NOT EXISTS knowledge_fts_au AFTER UPDATE ON knowledge_concepts BEGIN
            INSERT INTO knowledge_fts(knowledge_fts, rowid, title, description, tags, body_text)
            VALUES ('delete', old.rowid, old.title, old.description, old.tags, old.body_text);
            INSERT INTO knowledge_fts(rowid, title, description, tags, body_text)
            VALUES (new.rowid, new.title, new.description, new.tags, new.body_text);
        END;
    """)
    # Index rows that existed before this migration.
    cursor.execute("INSERT INTO knowledge_fts(knowledge_fts) VALUES ('rebuild')")


def _migrate_v5(cursor: sqlite3.Cursor) -> None:
    """The last Hindsight retain for each node that failed or was cancelled.
    Hindsight replays an operation_id it has already seen, whatever that
    operation's status, so a retry must be submitted under a new id."""
    _add_columns(cursor, ["hindsight_failed_operation_id"])


def _migrate_v6(cursor: sqlite3.Cursor) -> None:
    """The id Mnemosyne returned for each node's current memory. Mnemosyne
    can only forget a memory by id, so without it a deleted or rewritten
    node's memory stays behind forever."""
    _add_columns(cursor, ["mnemosyne_memory_id"])


def _migrate_v7(cursor: sqlite3.Cursor) -> None:
    """Memories still to be removed from Hindsight and Mnemosyne for
    concepts that left the catalogue without the delete tool removing them:
    their file was deleted, moved without an x-kyo-id, or replaced by another
    concept (kyo_mcp/store.py). The bridge removes them on the next sync
    (BridgeLayer.process_pending_deletions)."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS pending_deletions (
            node_id TEXT PRIMARY KEY,
            mnemosyne_memory_id TEXT,
            hindsight_operation_id TEXT,
            deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT
        )
    """)


def _migrate_v8(cursor: sqlite3.Cursor) -> None:
    """Whether a tombstoned concept was ever sent to Hindsight, so deleting
    it contacts Hindsight only when there is something there to remove.
    NULL, for tombstones from before this column, means unknown."""
    cursor.execute("ALTER TABLE pending_deletions ADD COLUMN hindsight_synced INTEGER")


def _migrate_v9(cursor: sqlite3.Cursor) -> None:
    """Indexed tag join table for exact tag filtering and taxonomy counts
    without scanning and JSON-decoding every concept row."""
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS concept_tags (
            concept_id TEXT NOT NULL,
            tag TEXT NOT NULL,
            PRIMARY KEY (concept_id, tag),
            FOREIGN KEY (concept_id) REFERENCES knowledge_concepts(id) ON DELETE CASCADE
        )
    """)
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_concept_tags_tag ON concept_tags(tag)"
    )
    rows = cursor.execute("SELECT id, tags FROM knowledge_concepts").fetchall()
    pairs = []
    for concept_id, raw_tags in rows:
        try:
            parsed_tags = json.loads(raw_tags or "[]")
        except (json.JSONDecodeError, TypeError):
            parsed_tags = []
        if isinstance(parsed_tags, list):
            for tag in dict.fromkeys(str(t) for t in parsed_tags if t):
                pairs.append((concept_id, tag))
    if pairs:
        cursor.executemany(
            "INSERT OR IGNORE INTO concept_tags (concept_id, tag) VALUES (?, ?)",
            pairs,
        )


# Hindsight state of a row: any of these set means Hindsight holds (or may
# hold, for an operation that failed part way) a document for the node.
_HINDSIGHT_STATE_COLUMNS = (
    "hindsight_synced_hash",
    "hindsight_operation_id",
    "hindsight_pending_hash",
    "hindsight_failed_operation_id",
)


# Append-only: each entry upgrades the schema from version i to i + 1, and
# PRAGMA user_version records how many have been applied.
MIGRATIONS: List[Callable[[sqlite3.Cursor], None]] = [
    _migrate_v1,
    _migrate_v2,
    _migrate_v3,
    _migrate_v4,
    _migrate_v5,
    _migrate_v6,
    _migrate_v7,
    _migrate_v8,
    _migrate_v9,
]


def _initialize_schema(connection: sqlite3.Connection) -> None:
    cursor = connection.cursor()
    version = cursor.execute("PRAGMA user_version").fetchone()[0]
    for target, migration in enumerate(MIGRATIONS[version:], start=version + 1):
        migration(cursor)
        cursor.execute(f"PRAGMA user_version = {target}")
    connection.commit()


def _open_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys = ON")
    _initialize_schema(connection)
    return connection


def get_connection(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Return the shared, initialized connection for the default or
    requested database, opening it on first use."""
    path = Path(db_path) if db_path is not None else default_db_path()
    key = str(path.resolve())
    with _lock:
        if key not in _connections:
            _connections[key] = _open_connection(path)
        return _connections[key]


def close_connections() -> None:
    """Close every cached connection (used between tests and at shutdown)."""
    with _lock:
        for connection in _connections.values():
            connection.close()
        _connections.clear()


def initialize_db(db_path: Path) -> None:
    """Create the catalogue schema at an explicit database path."""
    get_connection(db_path)


# Where a concept's OKF bundle path is kept inside the metadata JSON column.
# Stored there rather than in a column of its own so no schema migration is
# needed: migration numbers are positional, and another branch already
# claims v6. Prefixed so it can't collide with a producer's extension key.
BUNDLE_PATH_KEY = "_kyo_bundle_path"
# Also kept in the metadata JSON, for the bundle store (kyo_mcp/store.py):
# the stamp of the file a row was indexed from, and that file's raw
# `x-kyo-links` entries, from which the links table is rebuilt.
FILE_STAMP_KEY = "_kyo_file"
FILE_LINKS_KEY = "_kyo_links"
# content_revision of the row, which reviews are bound to.
REVISION_KEY = "_kyo_revision"


class ConceptExistsError(ValueError):
    """Raised by create_concept(update_existing=False) on an id collision."""


def _concept_row(
    validated: OKFConcept,
    verified: List[Dict[str, Any]],
    internal: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    data = validated.model_dump(mode="json")
    resource = data.get("resource") or {}
    metadata_obj = {
        **(data.get("metadata") or {}),
        "generated": data.get("generated"),
        "verified": verified,
        "sources": data.get("sources") or [],
        "stale_after": data.get("stale_after"),
        "superseded_by": data.get("superseded_by"),
        "ontology": data.get("ontology"),
        BUNDLE_PATH_KEY: data.get("bundle_path"),
        **(internal or {}),
    }
    return {
        "id": data["id"],
        "type": data["type"],
        "title": data.get("title"),
        "description": data.get("description"),
        "resource": resource.get("uri") or resource.get("url"),
        "status": data.get("status", "stable"),
        "tags": json.dumps(data.get("tags") or []),
        # Drop None values to keep the stored JSON clean.
        "metadata": json.dumps(
            {k: v for k, v in metadata_obj.items() if v is not None}
        ),
    }


def _sync_concept_tags(
    connection: sqlite3.Connection, concept_id: str, tags: List[str]
) -> None:
    connection.execute("DELETE FROM concept_tags WHERE concept_id = ?", (concept_id,))
    pairs = [(concept_id, t) for t in dict.fromkeys(tags) if t]
    if pairs:
        connection.executemany(
            "INSERT OR IGNORE INTO concept_tags (concept_id, tag) VALUES (?, ?)",
            pairs,
        )


def content_revision(concept: OKFConcept, body: str) -> str:
    """The review fingerprint shared by indexing and historical lookups."""
    content = [concept.type, concept.title, concept.description, body.rstrip("\n")]
    return hashlib.sha256(json.dumps(content).encode()).hexdigest()


def create_concept(
    concept_dict: Dict[str, Any],
    markdown_body: str = "",
    update_existing: bool = True,
    db_path: Optional[Path] = None,
    merge_history: bool = True,
    file_stamp: Optional[Dict[str, Any]] = None,
    file_links: Optional[List[Any]] = None,
) -> None:
    """Validate and persist a concept to the index.

    This writes the SQLite index only. The bundle files are the source of
    truth (kyo_mcp/store.py), so application code writes through
    `store.save_concept` instead. A row written here without a
    `file_stamp` has no file yet; the next `store.refresh` writes one.

    With update_existing=False, an existing id raises ConceptExistsError
    instead of being overwritten. With update_existing=True, an existing
    concept is replaced, but its verification history is kept: new
    `verified` entries are appended to the stored ones, not substituted.
    Its bundle path is kept too, unless concept_dict gives a new one.
    With merge_history=False (re-indexing a file, which is authoritative),
    the stored history is replaced instead.
    """
    validated = OKFConcept.model_validate(concept_dict)
    if not validated.id:
        raise ValueError("Concept id is required")
    concept_id: str = validated.id
    new_verified = [v.model_dump(exclude_none=True) for v in validated.verified or []]
    connection = get_connection(db_path)

    with _lock, connection:
        existing = connection.execute(
            "SELECT metadata FROM knowledge_concepts WHERE id = ?", (validated.id,)
        ).fetchone()
        if existing and not update_existing:
            raise ConceptExistsError(f"Concept {validated.id} already exists")

        stored = _load_json(existing["metadata"]) if existing else {}
        # Entries compare without None values, as documents write them.
        verified = [
            {k: v for k, v in entry.items() if v is not None}
            for entry in (stored.get("verified", []) if merge_history else [])
        ]
        verified += [v for v in new_verified if v not in verified]
        # Like verification history, the bundle path outlives a replace that
        # doesn't name one, so the node keeps its file (and inbound links)
        # on the next export. update_index_metadata changes or clears it.
        if validated.bundle_path is None and stored.get(BUNDLE_PATH_KEY):
            validated = validated.model_copy(
                update={"bundle_path": stored[BUNDLE_PATH_KEY]}
            )
        internal: Dict[str, Any] = {
            REVISION_KEY: content_revision(validated, markdown_body)
        }
        if file_stamp is not None:
            internal[FILE_STAMP_KEY] = file_stamp
        if file_links is not None:
            internal[FILE_LINKS_KEY] = file_links
        row = _concept_row(validated, verified, internal)
        row["body_text"] = markdown_body

        if existing:
            connection.execute(
                """
                UPDATE knowledge_concepts SET
                    type = :type, title = :title, description = :description,
                    resource = :resource, status = :status, tags = :tags,
                    metadata = :metadata, body_text = :body_text,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
                """,
                row,
            )
        else:
            # The concept is back (say, its file was restored), so its
            # memories must stay: cancel any pending deletion.
            connection.execute(
                "DELETE FROM pending_deletions WHERE node_id = ?", (validated.id,)
            )
            connection.execute(
                """
                INSERT INTO knowledge_concepts
                (id, type, title, description, resource, status, tags, metadata, body_text)
                VALUES (:id, :type, :title, :description, :resource, :status, :tags,
                        :metadata, :body_text)
                """,
                row,
            )
        _sync_concept_tags(connection, concept_id, validated.tags or [])


def update_concept(
    concept_id: str,
    changes: Dict[str, Any],
    markdown_body: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Apply a partial update to a stored concept, re-validating the result.
    Returns the updated concept, or None if it doesn't exist."""
    with _lock:
        current = get_concept_by_id(concept_id, db_path=db_path)
        if current is None:
            return None
        body: str = (
            markdown_body
            if markdown_body is not None
            else current.get("body_text") or ""
        )
        merged = {**current, **changes, "id": concept_id}
        create_concept(merged, body, update_existing=True, db_path=db_path)
        return get_concept_by_id(concept_id, db_path=db_path)


def delete_concept(
    concept_id: str, db_path: Optional[Path] = None, tombstone: bool = False
) -> bool:
    """Delete a concept and every link touching it. Returns False if it
    didn't exist.

    With tombstone=True, and if the concept was ever synced to Hindsight or
    Mnemosyne, it is recorded in pending_deletions with what's needed to
    remove those memories later, since the row that tracks them is going.
    """
    connection = get_connection(db_path)
    with _lock, connection:
        if tombstone:
            row = connection.execute(
                "SELECT mnemosyne_memory_id, mnemosyne_synced_hash, "
                + ", ".join(_HINDSIGHT_STATE_COLUMNS)
                + " FROM knowledge_concepts WHERE id = ?",
                (concept_id,),
            ).fetchone()
            if row is not None and any(row):
                connection.execute(
                    "INSERT OR REPLACE INTO pending_deletions "
                    "(node_id, mnemosyne_memory_id, hindsight_operation_id, "
                    "hindsight_synced) VALUES (?, ?, ?, ?)",
                    (
                        concept_id,
                        row["mnemosyne_memory_id"],
                        row["hindsight_operation_id"],
                        int(any(row[c] for c in _HINDSIGHT_STATE_COLUMNS)),
                    ),
                )
        connection.execute(
            "DELETE FROM knowledge_links WHERE source_id = ? OR target_id = ?",
            (concept_id, concept_id),
        )
        connection.execute(
            "DELETE FROM concept_tags WHERE concept_id = ?", (concept_id,)
        )
        cursor = connection.execute(
            "DELETE FROM knowledge_concepts WHERE id = ?", (concept_id,)
        )
    return cursor.rowcount > 0


def list_pending_deletions(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Concepts whose synced memories still need removing, oldest first."""
    rows = (
        get_connection(db_path)
        .execute("SELECT * FROM pending_deletions ORDER BY deleted_at, node_id")
        .fetchall()
    )
    return [dict(row) for row in rows]


def get_pending_deletion(
    node_id: str, db_path: Optional[Path] = None
) -> Optional[Dict[str, Any]]:
    row = (
        get_connection(db_path)
        .execute("SELECT * FROM pending_deletions WHERE node_id = ?", (node_id,))
        .fetchone()
    )
    return dict(row) if row else None


def holds_hindsight_copy(
    node_id: str, db_path: Optional[Path] = None
) -> Optional[bool]:
    """Whether Hindsight may hold a document for this node: True if the
    node (or its tombstone) records a sync, False if it never reached
    Hindsight, None if unknown (a tombstone from before Kyo recorded it)."""
    conn = get_connection(db_path)
    row = conn.execute(
        "SELECT "
        + ", ".join(_HINDSIGHT_STATE_COLUMNS)  # nosec B608
        + " FROM knowledge_concepts WHERE id = ?",
        (node_id,),
    ).fetchone()
    if row is not None:
        return any(row)
    tombstone = conn.execute(
        "SELECT hindsight_synced FROM pending_deletions WHERE node_id = ?", (node_id,)
    ).fetchone()
    if tombstone is None:
        return False
    return None if tombstone[0] is None else bool(tombstone[0])


def clear_pending_deletion(node_id: str, db_path: Optional[Path] = None) -> bool:
    """Drop a tombstone: its memories are gone, or are to be kept."""
    conn = get_connection(db_path)
    with _lock, conn:
        return (
            conn.execute(
                "DELETE FROM pending_deletions WHERE node_id = ?", (node_id,)
            ).rowcount
            > 0
        )


def record_pending_deletion_failure(
    node_id: str, error: str, db_path: Optional[Path] = None
) -> None:
    conn = get_connection(db_path)
    with _lock, conn:
        conn.execute(
            "UPDATE pending_deletions SET attempts = attempts + 1, last_error = ? "
            "WHERE node_id = ?",
            (error, node_id),
        )


def _load_json(raw: Optional[str]) -> Dict[str, Any]:
    try:
        return json.loads(raw or "{}") or {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _deserialize_concept(row: sqlite3.Row) -> Dict[str, Any]:
    row_dict = dict(row)
    try:
        row_dict["tags"] = json.loads(row_dict.get("tags") or "[]")
    except (json.JSONDecodeError, TypeError):
        row_dict["tags"] = []

    metadata = _load_json(row_dict.get("metadata"))
    row_dict["revision"] = metadata.pop(REVISION_KEY, None)
    row_dict["generated"] = metadata.pop("generated", None)
    row_dict["verified"] = metadata.pop("verified", [])
    row_dict["sources"] = metadata.pop("sources", [])
    row_dict["stale_after"] = metadata.pop("stale_after", None)
    row_dict["superseded_by"] = metadata.pop("superseded_by", None)
    row_dict["ontology"] = metadata.pop("ontology", None)
    row_dict["bundle_path"] = metadata.pop(BUNDLE_PATH_KEY, None)
    row_dict["file_stamp"] = metadata.pop(FILE_STAMP_KEY, None)
    row_dict["file_links"] = metadata.pop(FILE_LINKS_KEY, None)
    # What remains is OKFConcept.metadata: arbitrary extra keys, stored
    # alongside the trust fields above in the same JSON column.
    row_dict["metadata"] = metadata
    row_dict["resource"] = (
        {"uri": row_dict["resource"]} if row_dict.get("resource") else None
    )
    return row_dict


# Dropped from a search query before building the FTS5 MATCH expression.
# search_knowledge's docstring used to say "every word must match", which
# is precise for a deliberate keyword query but returns nothing for a
# conversational one ("what concepts are synced" has no node containing
# all four of those literal words). Stripping stopwords first means the
# strict AND match only has to cover the words that actually carry
# meaning; _fts_terms below still falls back further, to an OR match,
# when even that comes up empty.
_STOPWORDS = frozenset("""
    a an the is are was were be been being do does did what which who
    whom this that these those of in on at to for and or but with about
    from as it its we you i me my our us
    """.split())


def _fts_terms(search_term: str) -> List[str]:
    """Split free text into search terms, dropping stopwords, unless
    that would leave nothing to search for. Then the original words are
    kept, so the query still runs (and legitimately finds nothing) rather
    than silently searching for an empty string."""
    words = search_term.split()
    filtered = [w for w in words if w.lower() not in _STOPWORDS]
    return filtered or words


def _fts_match(terms: List[str], match_all: bool) -> str:
    """Build an FTS5 MATCH expression from `terms`, each a quoted prefix
    term so user input can't produce FTS5 query syntax. AND (match_all)
    requires every term to hit; OR requires only one, still bm25-ranked
    so rows matching more terms naturally score above rows matching one."""
    quoted = [f'"{t.replace(chr(34), chr(34) * 2)}"*' for t in terms if t]
    return (" AND " if match_all else " OR ").join(quoted)


# Column weights for FTS5 BM25 ranking over (title, description, tags,
# body_text). Title and description hits outrank incidental body mentions.
_FTS_BM25_WEIGHTS = "10.0, 5.0, 4.0, 1.0"
_SNIPPET_START = "\x01"
_SNIPPET_END = "\x02"


def _format_snippet(raw: Optional[str]) -> Optional[str]:
    """Turn an FTS5 snippet marked with control-character sentinels into a
    clean one-line markdown excerpt, or None when the body column had no
    highlighted match."""
    if not raw or _SNIPPET_START not in raw:
        return None
    collapsed = " ".join(raw.split())
    return collapsed.replace(_SNIPPET_START, "**").replace(_SNIPPET_END, "**")


# Bodies longer than this (in characters) are worth reading by section: the
# search says which sections matched. A shorter one costs no more to read
# whole than to ask about twice.
LARGE_BODY = 4000
_HIGHLIGHTED = re.compile(f"{_SNIPPET_START}(.*?){_SNIPPET_END}", re.DOTALL)


def _matching_sections(marked: str) -> List[str]:
    """Headings of the sections a query matched in, given the body with its
    matches marked: most distinct words first, then in reading order."""
    scored = []
    for section in body_sections(marked)[1]:
        text = marked[section.start : section.own_end]
        words = {w.lower() for w in _HIGHLIGHTED.findall(text)}
        if words:
            heading = section.heading.replace(_SNIPPET_START, "")
            scored.append((-len(words), heading.replace(_SNIPPET_END, "")))
    scored.sort(key=lambda s: s[0])
    return list(dict.fromkeys(heading for _, heading in scored))


_METADATA_COLUMNS = (
    "c.id, c.type, c.title, c.description, c.resource, c.status, "
    "c.tags, c.metadata, c.updated_at"
)


def query_catalog(
    type_filter: Optional[str] = None,
    search_term: Optional[str] = None,
    db_path: Optional[Path] = None,
    limit: Optional[int] = None,
    tags: Optional[List[str]] = None,
    status: Optional[str] = None,
    include_snippets: bool = False,
    include_body: bool = True,
    include_partial: bool = False,
) -> List[Dict[str, Any]]:
    """List concepts, optionally filtered by type, tags, status, and a search
    over title, description, tags, and body, ranked by weighted BM25
    relevance (title > description > tags > body). A query matching every term
    (as a prefix) is tried first; if that finds nothing and the query has more
    than one word, it's retried requiring only one term to match, so a
    natural-language query still surfaces the closest results instead of
    coming back empty. Deprecated concepts come after the others that match as
    well. An empty search_term lists concepts newest first.

    When `tags` is given, every listed tag must be present on the concept.
    When `include_snippets` is True and `search_term` is non-empty, each
    returned dict also carries `match_snippet` (a short highlighted excerpt
    when the query matched in `body_text`, else None), and, if its body is
    longer than LARGE_BODY, `body_chars` and `match_sections` (the headings
    it matched under). Pass
    `include_body=False` when callers only need metadata, avoiding reading
    large `body_text` columns from SQLite.

    With `include_partial`, concepts matching only some of the terms follow
    those matching all of them, and every dict carries `partial_match` and
    `_score` (its relevance, higher is better). A caller that filters the
    rows further needs this: filtering can remove every full match.
    first_matches then picks what to show, and drops `_score`."""
    connection = get_connection(db_path)
    terms = _fts_terms(search_term) if search_term else []
    required_tags = [t for t in dict.fromkeys(tags or []) if t]
    select_cols = "c.*" if include_body else _METADATA_COLUMNS

    def run(fts: str) -> List[sqlite3.Row]:
        params: List[Any] = []
        if fts:
            snippet_col = (
                ", snippet(knowledge_fts, 3, char(1), char(2), '...', 24) "
                "AS _match_snippet, length(c.body_text) AS _body_chars, "
                f"CASE WHEN length(c.body_text) > {LARGE_BODY} THEN "
                "highlight(knowledge_fts, 3, char(1), char(2)) END AS _marked_body"
                if include_snippets
                else ""
            )
            sql = (
                f"SELECT {select_cols}{snippet_col}, "
                f"-bm25(knowledge_fts, {_FTS_BM25_WEIGHTS}) AS _score "
                "FROM knowledge_fts f "
                "JOIN knowledge_concepts c ON c.rowid = f.rowid "
                "WHERE knowledge_fts MATCH ?"
            )
            params.append(fts)
        else:
            sql = f"SELECT {select_cols} FROM knowledge_concepts c WHERE 1=1"
        if type_filter:
            sql += " AND c.type = ?"
            params.append(type_filter)
        if status:
            sql += " AND c.status = ?"
            params.append(status)
        for tag in required_tags:
            sql += (
                " AND EXISTS (SELECT 1 FROM concept_tags ct "
                "WHERE ct.concept_id = c.id AND ct.tag = ?)"
            )
            params.append(tag)
        sql += (
            " ORDER BY c.status IS 'deprecated', "
            f"bm25(knowledge_fts, {_FTS_BM25_WEIGHTS})"
            if fts
            else " ORDER BY c.updated_at DESC, c.id"
        )
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return connection.execute(sql, params).fetchall()

    rows = run(_fts_match(terms, match_all=True)) if terms else run("")
    full_ids = {row["id"] for row in rows}
    if len(terms) > 1 and (include_partial or not rows):
        some = run(_fts_match(terms, match_all=False))
        rows += [row for row in some if row["id"] not in full_ids]
        if limit:
            rows = rows[:limit]

    results: List[Dict[str, Any]] = []
    for row in rows:
        item = _deserialize_concept(row)
        score = item.pop("_score", None)
        if include_snippets:
            raw_snippet = item.pop("_match_snippet", None)
            item["match_snippet"] = _format_snippet(raw_snippet)
            body_chars = item.pop("_body_chars", None)
            marked = item.pop("_marked_body", None)
            if marked:
                item["body_chars"] = body_chars
                item["match_sections"] = _matching_sections(marked)
        if include_partial:
            item["partial_match"] = bool(terms) and item["id"] not in full_ids
            item["_score"] = score
        results.append(item)
    return results


# When something matches every term, partial matches only fill a short list
# up to this many: enough to show a better match that lacks one word,
# without padding every search to its limit.
_PARTIAL_FILL = 5
# A partial match scoring under this share of the best match is marked weak.
# How well a share fits depends on the notes, so a weak match is shown in
# brief, never hidden.
_PARTIAL_SHARE = 0.5


def first_matches(
    rows: List[Dict[str, Any]], limit: Optional[int] = None
) -> List[Dict[str, Any]]:
    """The rows of query_catalog(include_partial=True) to show: full matches
    up to `limit`, then partial ones while there are fewer than
    _PARTIAL_FILL. With no full match, partial ones up to `limit`. Partial
    ones far weaker than the best match (_PARTIAL_SHARE) carry `weak_match`;
    a deprecated concept doesn't set that bar for current ones."""
    current = [r for r in rows if r.get("status") != "deprecated"]
    best = max((r.get("_score") or 0.0 for r in current or rows), default=0.0)
    full = [r for r in rows if not r.get("partial_match")]
    partial = [r for r in rows if r.get("partial_match")]
    if full:
        partial = partial[: max(0, _PARTIAL_FILL - len(full))]
    shown = []
    for row in (full + partial)[:limit]:
        row = dict(row)
        score = row.pop("_score", None) or 0.0
        if row.get("partial_match") and score < best * _PARTIAL_SHARE:
            row["weak_match"] = True
        shown.append(row)
    return shown


# How close a note must be to be worth naming: its score for another note's
# title and description, as a share of that note's own. Measured on a real
# catalogue of 273 notes, 0.25 named something for 59% of them, and 37% of
# what it named was already linked by hand; 0.15 named something for 93%.
_CLOSE = 0.25
# In a very small catalogue most words are in most notes, so no word tells
# notes apart and every score is near zero.
_MIN_OWN_SCORE = 1.0
_MAX_CLOSE_WORDS = 40


def close_concepts(
    concept_id: str, limit: int = 3, db_path: Optional[Path] = None
) -> List[Dict[str, str]]:
    """Up to `limit` current concepts, as id and title, that say much the
    same as this one and aren't linked with it, closest first."""
    connection = get_connection(db_path)
    row = connection.execute(
        "SELECT title, description FROM knowledge_concepts WHERE id = ?",
        (concept_id,),
    ).fetchone()
    if row is None:
        return []
    text = f"{row['title'] or ''} {row['description'] or ''}".lower()
    words = [
        w
        for w in dict.fromkeys(re.findall(r"\w+", text))
        if len(w) > 1 and w not in _STOPWORDS
    ][:_MAX_CLOSE_WORDS]
    if not words:
        return []
    scored = (
        "SELECT c.id AS id, c.title AS title, c.status AS status, "
        f"-bm25(knowledge_fts, {_FTS_BM25_WEIGHTS}) AS score "
        "FROM knowledge_fts f JOIN knowledge_concepts c ON c.rowid = f.rowid "
        "WHERE knowledge_fts MATCH ?"
    )
    match = " OR ".join(f'"{w}"' for w in words)
    own = connection.execute(f"{scored} AND c.id = ?", (match, concept_id)).fetchone()
    if own is None or own["score"] < _MIN_OWN_SCORE:
        return []
    linked = {concept_id}
    for link in get_links(concept_id, db_path=db_path):
        linked.update((link["source_id"], link["target_id"]))
    ranked = connection.execute(
        f"{scored} ORDER BY score DESC LIMIT ?", (match, limit + len(linked) + 20)
    )
    close = [
        {"id": r["id"], "title": r["title"] or ""}
        for r in ranked
        if r["id"] not in linked
        and is_current_status(r["status"])
        and r["score"] >= _CLOSE * own["score"]
    ]
    return close[:limit]


_SEARCH_FIELDS = {
    "title": "title",
    "description": "description",
    "tags": "tags",
    "body_text": "body",
}


def explain_matches(
    rows: List[Dict[str, Any]], search_term: str, db_path: Optional[Path] = None
) -> None:
    """Give each row `explain`: which words matched in which fields, and
    which matched nowhere. A row standing in for a deprecated concept
    (`replaces`, with its id) is explained by the concept that matched.
    Asks the index one word and one field at a time, so stems and prefixes
    count exactly as they do in the search itself."""
    connection = get_connection(db_path)
    terms = list(dict.fromkeys(_fts_terms(search_term)))
    matched_ids = [(r.get("replaces") or r)["id"] for r in rows]
    found: Dict[str, Dict[str, List[str]]] = {i: {} for i in matched_ids}
    marks = ", ".join("?" * len(found))
    for column, field in _SEARCH_FIELDS.items():
        for term in terms:
            hits = connection.execute(
                "SELECT c.id FROM knowledge_fts f "
                "JOIN knowledge_concepts c ON c.rowid = f.rowid "
                f"WHERE knowledge_fts MATCH ? AND c.id IN ({marks})",
                [f"{column} : {_fts_match([term], match_all=True)}", *found],
            )
            for hit in hits:
                found[hit["id"]].setdefault(field, []).append(term)
    for row, matched_id in zip(rows, matched_ids, strict=True):
        fields = found[matched_id]
        seen = {term for words in fields.values() for term in words}
        kind = "some words" if row.get("partial_match") else "all words"
        row["explain"] = {
            "match": kind if terms else "filters only",
            "fields": fields,
            "unmatched": [term for term in terms if term not in seen],
        }


def catalogue_stats(
    tag_limit: int = 50, db_path: Optional[Path] = None
) -> Dict[str, Any]:
    """Summary counts for the catalogue: totals, types, statuses, trust
    tiers, freshness, and the most-used tags."""
    conn = get_connection(db_path)
    total_concepts = conn.execute("SELECT COUNT(*) FROM knowledge_concepts").fetchone()[
        0
    ]
    total_links = conn.execute("SELECT COUNT(*) FROM knowledge_links").fetchone()[0]
    types = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT type, COUNT(*) AS n FROM knowledge_concepts "
            "GROUP BY type ORDER BY n DESC, type"
        ).fetchall()
    }
    statuses = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT COALESCE(NULLIF(status, ''), 'stable') AS s, COUNT(*) AS n "
            "FROM knowledge_concepts GROUP BY s ORDER BY n DESC, s"
        ).fetchall()
    }
    total_tags = conn.execute(
        "SELECT COUNT(DISTINCT tag) FROM concept_tags"
    ).fetchone()[0]
    tag_rows = conn.execute(
        "SELECT tag, COUNT(*) AS n FROM concept_tags "
        "GROUP BY tag ORDER BY n DESC, tag LIMIT ?",
        (max(0, tag_limit),),
    ).fetchall()
    tags = {row[0]: row[1] for row in tag_rows}

    tiers = {"Human-Reviewed": 0, "Machine-Confirmed": 0, "Unverified": 0}
    freshness_counts = {"fresh": 0, "stale": 0, "malformed": 0}
    for (raw_meta,) in conn.execute(
        "SELECT metadata FROM knowledge_concepts"
    ).fetchall():
        meta = _load_json(raw_meta)
        tier = trust_tier(
            meta.get("verified"), meta.get("generated"), meta.get(REVISION_KEY)
        )
        tiers[tier] += 1
        freshness_counts[freshness(meta.get("stale_after"))] += 1

    return {
        "concepts": total_concepts,
        "links": total_links,
        "types": types,
        "statuses": statuses,
        "trust_tiers": tiers,
        "freshness": freshness_counts,
        "total_tags": total_tags,
        "tags": tags,
    }


def get_concept_by_id(
    concept_id: str, db_path: Optional[Path] = None
) -> Optional[Dict[str, Any]]:
    conn = get_connection(db_path)
    row = conn.execute(
        "SELECT * FROM knowledge_concepts WHERE id = ?", (concept_id,)
    ).fetchone()
    if not row:
        return None

    return _deserialize_concept(row)


def update_node_verified(
    node_id: str, new_verified_actor: dict, db_path: Optional[Path] = None
) -> bool:
    """Record a human verification event in the index. `by` may be given
    bare ("alice") or already prefixed ("human:alice"); either is stored as
    "human:alice".

    Index only: application code uses `store.verify_concept`, which writes
    the file. This clears the row's file stamp, so the next `store.refresh`
    writes the change to the file instead of the two disagreeing."""
    conn = get_connection(db_path)
    with _lock, conn:
        row = conn.execute(
            "SELECT metadata FROM knowledge_concepts WHERE id = ?", (node_id,)
        ).fetchone()
        if not row:
            return False

        meta = _load_json(row[0])
        verified_list = meta.get("verified", [])

        actor = new_verified_actor.get("by", "").removeprefix("human:")
        new_entry = {**new_verified_actor, "by": f"human:{actor}"}
        if new_entry not in verified_list:
            verified_list.append(new_entry)
        meta["verified"] = verified_list
        meta.pop(FILE_STAMP_KEY, None)

        conn.execute(
            "UPDATE knowledge_concepts SET metadata = ? WHERE id = ?",
            (json.dumps(meta), node_id),
        )
    return True


_SYNC_HASH_COLUMNS = {
    "hindsight": "hindsight_synced_hash",
    "mnemosyne": "mnemosyne_synced_hash",
}


def get_sync_hash(
    node_id: str, system: str, db_path: Optional[Path] = None
) -> Optional[str]:
    """Return the content hash last successfully synced to `system`
    ("hindsight" or "mnemosyne") for this node, or None if it has never
    been synced (or the node doesn't exist)."""
    # column is whitelisted in _SYNC_HASH_COLUMNS, cannot be user-controlled
    column = _SYNC_HASH_COLUMNS[system]
    conn = get_connection(db_path)
    row = conn.execute(
        f"SELECT {column} FROM knowledge_concepts WHERE id = ?",  # nosec B608
        (node_id,),
    ).fetchone()
    return row[0] if row else None


def set_sync_hash(
    node_id: str,
    system: str,
    content_hash: Optional[str],
    db_path: Optional[Path] = None,
) -> None:
    """Record that `content_hash` is what's currently synced to `system`
    for this node, so a future sync with the same hash can be skipped."""
    # column is whitelisted in _SYNC_HASH_COLUMNS, cannot be user-controlled
    column = _SYNC_HASH_COLUMNS[system]
    conn = get_connection(db_path)
    with _lock, conn:
        conn.execute(
            f"UPDATE knowledge_concepts SET {column} = ? WHERE id = ?",  # nosec B608
            (content_hash, node_id),
        )


def get_mnemosyne_memory_id(
    node_id: str, db_path: Optional[Path] = None
) -> Optional[str]:
    """Return the id of this node's current Mnemosyne memory, or None if
    it was never synced (or was synced before ids were tracked)."""
    conn = get_connection(db_path)
    row = conn.execute(
        "SELECT mnemosyne_memory_id FROM knowledge_concepts WHERE id = ?",
        (node_id,),
    ).fetchone()
    return row[0] if row else None


def set_mnemosyne_memory_id(
    node_id: str, memory_id: Optional[str], db_path: Optional[Path] = None
) -> None:
    conn = get_connection(db_path)
    with _lock, conn:
        conn.execute(
            "UPDATE knowledge_concepts SET mnemosyne_memory_id = ? WHERE id = ?",
            (memory_id, node_id),
        )


def get_hindsight_operation(
    node_id: str, db_path: Optional[Path] = None
) -> Optional[tuple[str, str]]:
    """Return (operation_id, pending_content_hash) for an in-flight async
    Hindsight retain submitted for this node, or None if there isn't one."""
    conn = get_connection(db_path)
    row = conn.execute(
        "SELECT hindsight_operation_id, hindsight_pending_hash "
        "FROM knowledge_concepts WHERE id = ?",
        (node_id,),
    ).fetchone()
    if not row or not row[0]:
        return None
    return (row[0], row[1])


def list_pending_hindsight_operations(db_path: Optional[Path] = None) -> List[str]:
    """Return the ids of every node with an in-flight Hindsight retain."""
    conn = get_connection(db_path)
    rows = conn.execute(
        "SELECT id FROM knowledge_concepts WHERE hindsight_operation_id IS NOT NULL"
    ).fetchall()
    return [row[0] for row in rows]


def set_hindsight_operation(
    node_id: str,
    operation_id: str,
    pending_hash: str,
    db_path: Optional[Path] = None,
) -> None:
    """Record that `operation_id` is the in-flight async Hindsight retain
    for this node's `pending_hash` content, so a later status check knows
    what to poll for and what to promote to hindsight_synced_hash on
    completion."""
    conn = get_connection(db_path)
    with _lock, conn:
        conn.execute(
            "UPDATE knowledge_concepts "
            "SET hindsight_operation_id = ?, hindsight_pending_hash = ? "
            "WHERE id = ?",
            (operation_id, pending_hash, node_id),
        )


def clear_hindsight_operation(node_id: str, db_path: Optional[Path] = None) -> None:
    """Clear a node's in-flight Hindsight operation tracking, once it's
    resolved (completed, failed, cancelled, or found stale). Leaving it
    set would make every later sync_to_hindsight call think one is still
    pending and refuse to submit a fresh one."""
    conn = get_connection(db_path)
    with _lock, conn:
        conn.execute(
            "UPDATE knowledge_concepts "
            "SET hindsight_operation_id = NULL, hindsight_pending_hash = NULL "
            "WHERE id = ?",
            (node_id,),
        )


def get_failed_hindsight_operation(
    node_id: str, db_path: Optional[Path] = None
) -> Optional[str]:
    """Return the id of this node's last failed or cancelled Hindsight
    retain, or None."""
    conn = get_connection(db_path)
    row = conn.execute(
        "SELECT hindsight_failed_operation_id FROM knowledge_concepts WHERE id = ?",
        (node_id,),
    ).fetchone()
    return row[0] if row else None


def fail_hindsight_operation(
    node_id: str, operation_id: str, db_path: Optional[Path] = None
) -> None:
    """Clear a node's in-flight operation and remember it as failed, so the
    next submission uses a fresh operation_id instead of replaying it."""
    conn = get_connection(db_path)
    with _lock, conn:
        conn.execute(
            "UPDATE knowledge_concepts "
            "SET hindsight_operation_id = NULL, hindsight_pending_hash = NULL, "
            "hindsight_failed_operation_id = ? "
            "WHERE id = ?",
            (operation_id, node_id),
        )


def create_link(
    source_id: str, target_id: str, relation_type: str, db_path: Optional[Path] = None
) -> None:
    conn = get_connection(db_path)
    with _lock, conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO knowledge_links (source_id, target_id, relation_type)
            VALUES (?, ?, ?)
            """,
            (source_id, target_id, relation_type),
        )


def delete_link(
    source_id: str,
    target_id: str,
    relation_type: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> int:
    """Delete links from source to target (only of `relation_type` if
    given). Returns how many were removed."""
    conn = get_connection(db_path)
    sql = "DELETE FROM knowledge_links WHERE source_id = ? AND target_id = ?"
    params: List[Any] = [source_id, target_id]
    if relation_type:
        sql += " AND relation_type = ?"
        params.append(relation_type)
    with _lock, conn:
        return conn.execute(sql, params).rowcount


def get_links(
    node_id: str, direction: str = "both", db_path: Optional[Path] = None
) -> List[Dict[str, Any]]:
    """Links touching a node: "out" (node is the source), "in" (node is the
    target), or "both"."""
    if direction not in ("in", "out", "both"):
        raise ValueError("direction must be 'in', 'out', or 'both'")
    conn = get_connection(db_path)
    clauses = []
    params: List[Any] = []
    if direction in ("out", "both"):
        clauses.append("source_id = ?")
        params.append(node_id)
    if direction in ("in", "both"):
        clauses.append("target_id = ?")
        params.append(node_id)
    rows = conn.execute(
        "SELECT source_id, target_id, relation_type FROM knowledge_links "
        f"WHERE {' OR '.join(clauses)} ORDER BY created_at",  # nosec B608
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def get_all_links(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    conn = get_connection(db_path)
    rows = conn.execute(
        "SELECT source_id, target_id, relation_type FROM knowledge_links"
    ).fetchall()
    return [dict(row) for row in rows]


def update_index_metadata(
    concept_id: str, values: Dict[str, Any], db_path: Optional[Path] = None
) -> None:
    """Set (or, with None, remove) internal keys in a row's metadata JSON
    without touching its content or updated_at."""
    conn = get_connection(db_path)
    with _lock, conn:
        row = conn.execute(
            "SELECT metadata FROM knowledge_concepts WHERE id = ?", (concept_id,)
        ).fetchone()
        if row is None:
            return
        metadata = _load_json(row["metadata"])
        for key, value in values.items():
            if value is None:
                metadata.pop(key, None)
            else:
                metadata[key] = value
        conn.execute(
            "UPDATE knowledge_concepts SET metadata = ? WHERE id = ?",
            (json.dumps(metadata), concept_id),
        )


def touch_concept(concept_id: str, db_path: Optional[Path] = None) -> bool:
    """Mark a concept recently used by bumping updated_at, content unchanged.
    Index only: recency is catalogue state, not part of the concept."""
    conn = get_connection(db_path)
    with _lock, conn:
        return (
            conn.execute(
                "UPDATE knowledge_concepts SET updated_at = CURRENT_TIMESTAMP "
                "WHERE id = ?",
                (concept_id,),
            ).rowcount
            > 0
        )


def find_concept_by_bundle_path(
    bundle_path: str, db_path: Optional[Path] = None
) -> Optional[Dict[str, Any]]:
    """The concept last exported to, or imported from, `bundle_path`."""
    row = (
        get_connection(db_path)
        .execute(
            "SELECT * FROM knowledge_concepts "
            "WHERE json_extract(metadata, ?) = ? LIMIT 1",
            (f"$.{BUNDLE_PATH_KEY}", bundle_path),
        )
        .fetchone()
    )
    return _deserialize_concept(row) if row else None


def resolve_name(name: str, db_path: Optional[Path] = None) -> str:
    """The id of the concept a person or agent named: by its id, or by its
    path from the bundle root, with or without a leading `/` and `.md`. A
    name nothing has comes back as it is, for the caller to report."""
    if get_concept_by_id(name, db_path):
        return name
    path = name.strip().lstrip("/").removesuffix(".md")
    found = find_concept_by_bundle_path(path, db_path) if path else None
    return found["id"] if found else name


def delete_outgoing_links(source_id: str, db_path: Optional[Path] = None) -> int:
    """Delete every link whose source is `source_id`. Returns how many."""
    conn = get_connection(db_path)
    with _lock, conn:
        return conn.execute(
            "DELETE FROM knowledge_links WHERE source_id = ?", (source_id,)
        ).rowcount


def replace_links(
    updates: Dict[str, List[Tuple[str, str]]], db_path: Optional[Path] = None
) -> None:
    """Replace outgoing links for every source_id in `updates` inside a
    single SQLite transaction, avoiding per-node/per-edge commits during
    link rebuilds."""
    if not updates:
        return
    conn = get_connection(db_path)
    with _lock, conn:
        conn.executemany(
            "DELETE FROM knowledge_links WHERE source_id = ?",
            [(source_id,) for source_id in updates],
        )
        inserts = [
            (source_id, target_id, rel)
            for source_id, links in updates.items()
            for target_id, rel in links
        ]
        if inserts:
            conn.executemany(
                "INSERT OR IGNORE INTO knowledge_links "
                "(source_id, target_id, relation_type) VALUES (?, ?, ?)",
                inserts,
            )
