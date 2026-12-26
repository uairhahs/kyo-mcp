"""The bundle store: OKF concept files are Kyo's source of truth.

The catalogue lives in a directory of OKF v0.3 concept files, the bundle
(docs/SPEC.md §3). SQLite (database.py) is an index derived from it: search,
the link graph, and Kyo's own sync state. Every write goes through this
module, which writes the file first and then re-indexes it, so the index
never holds anything the files don't.

Edits made to the files directly (an editor, git, a sync tool) are picked
up by `refresh`, which every MCP tool and CLI command runs first. It only
re-reads files whose size or mtime changed, and only re-indexes those whose
content hash changed.

Safety rules:
- A row is removed from the index only if it was indexed from a file and
  that file is gone. Rows with no file yet (a catalogue from before the
  bundle store, or written straight to the index) are written out to files
  instead, so upgrading can't lose a catalogue.
- A file that fails to parse (say, mid-edit) keeps its last indexed
  version and is reported, until it parses again. A markdown file that
  was never a concept (no frontmatter or no `type`, such as a README) is
  skipped, as §3.2 says, and listed in the report's `not_concepts`.
- A file's identity is its `x-kyo-id` (`kyo_id` in files Kyo 0.2 wrote),
  else an id derived from its path (bundle_format.path_derived_id). If two
  files claim one id (a copy, a sync conflict), the first by path keeps it
  and the other is indexed under its path-derived id, with a warning.
"""

import contextlib
import errno
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

if sys.platform == "win32":  # pragma: no cover - exercised by the Windows CI job
    import msvcrt

    def _acquire(fd: int) -> None:
        """Lock the lock file's first byte, waiting as long as it takes.
        LK_LOCK itself gives up after ten one-second tries; flock waits."""
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                return
            except OSError as e:
                if e.errno != errno.EDEADLOCK:
                    raise

    def _try_acquire(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _release(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _acquire(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _try_acquire(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _release(fd: int) -> None:
        pass  # closing the descriptor releases the flock


from kyo_mcp import database as db
from kyo_mcp import history
from kyo_mcp.bundle_format import (
    DEFAULT_RELATION,
    KYO_CONFLICTS_KEY,
    KYO_LINKS_KEY,
    LEGACY_LINKS_KEY,
    PATH_FIELD_RELATIONS,
    allows_root_fallback,
    append_links_block,
    available_id,
    body_link_targets,
    concept_files,
    declared_version,
    is_host_path,
    is_valid_bundle_path,
    is_valid_kyo_id,
    link_label,
    one_line,
    path_derived_id,
    path_field_values,
    relative_link,
    resolve_link,
    resolve_path_field,
    rewrite_body_links,
    rewrite_link,
    rewrite_path_field,
    slugify,
    strip_links_block,
    suggested_path,
)
from kyo_mcp.common import VERSION, release_number
from kyo_mcp.okf_schema import (
    NotAConceptError,
    OKFConcept,
    carry_reviews,
    render_document,
)

_lock = threading.RLock()
# Lock file -> (open descriptor, nesting depth) for the locks this process
# holds. Guarded by _lock, which is held for as long as any entry exists.
_held: Dict[Path, Tuple[int, int]] = {}
# Lock file -> what the writes under that lock are for (begin_action).
_actions: Dict[Path, str] = {}
# Called after each commit, under the lock, so they must be quick (sync.py).
on_commit: List[Callable[[], None]] = []


def bundle_dir(db_path: Optional[Path] = None) -> Path:
    """The bundle that is the store for a database: $KYO_BUNDLE_DIR for the
    default database, else a `bundle` directory next to the database."""
    if db_path is None:
        configured = os.environ.get("KYO_BUNDLE_DIR")
        if configured:
            return Path(configured).expanduser().resolve()
        db_path = db.default_db_path()
    return Path(db_path).expanduser().resolve().parent / "bundle"


def concept_file(bundle_path: str, db_path: Optional[Path] = None) -> Path:
    return bundle_dir(db_path) / f"{bundle_path}.md"


def _lock_file(db_path: Optional[Path]) -> Path:
    path = Path(db_path) if db_path is not None else db.default_db_path()
    path = path.expanduser().resolve()
    return path.with_name(f"{path.name}.lock")


@contextlib.contextmanager
def locked(db_path: Optional[Path] = None) -> Iterator[None]:
    """Hold the store's lock: one writer at a time across threads and
    processes. Every MCP server process and the CLI share one store, and a
    write is several steps (refresh, choose a free path, write the file,
    re-index), so without this two processes can pick the same path and
    one silently replaces the other's file. Reentrant within a thread.

    An exclusive lock on a file beside the database (flock, or msvcrt's
    byte lock on Windows); the system drops it when the process exits, so a
    crashed process never leaves it held.

    The writes made under one outermost lock are one action: they become
    one commit in the history, if there is one (begin_action).
    """
    with _lock:
        file = _lock_file(db_path)
        fd, depth = _held.get(file, (-1, 0))
        if depth == 0:
            file.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(file, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                _acquire(fd)
            except BaseException:
                os.close(fd)
                raise
        _held[file] = (fd, depth + 1)
        try:
            yield
            if depth == 0 and file in _actions:
                _commit(_actions[file], db_path)
        finally:
            if depth == 0:
                _actions.pop(file, None)
                del _held[file]
                try:
                    _release(fd)
                finally:
                    os.close(fd)
            else:
                _held[file] = (fd, depth)


@contextlib.contextmanager
def only_one(file: Path, wait: float = 0) -> Iterator[bool]:
    """Hold a lock file apart from the store's, for work that is long but
    mustn't block writes. Yields False if another process still has it
    after `wait` seconds."""
    file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(file, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + wait
    got = False
    try:
        while not (got := _try_acquire(fd)) and time.monotonic() < deadline:
            time.sleep(0.2)
        yield got
    finally:
        if got:
            _release(fd)
        os.close(fd)


def history_repository(db_path: Optional[Path] = None) -> Path:
    """Where the bundle's git history is kept, if it has one (history.py)."""
    path = Path(db_path) if db_path is not None else db.default_db_path()
    return path.expanduser().resolve().parent / history.REPOSITORY


def _commit(message: Optional[str], db_path: Optional[Path]) -> None:
    if history.commit(history_repository(db_path), bundle_dir(db_path), message):
        for listener in on_commit:
            listener()


def begin_action(message: str, db_path: Optional[Path] = None) -> None:
    """Say what the coming writes are for. Call it under the lock, after the
    refresh and before the first write.

    The first call under a lock names the action, so a move that rewrites
    ten files is one commit, called a move. Edits already waiting in the
    bundle are committed first, so they aren't taken for part of it. If
    the action raises, nothing is committed under its name; what it did
    write is committed with the next edits found."""
    file = _lock_file(db_path)
    if file not in _held:
        raise RuntimeError("begin_action needs the store's lock")
    if file not in _actions:
        _record_outside_edits(db_path)
        _actions[file] = one_line(message)


def _record_outside_edits(db_path: Optional[Path]) -> None:
    _commit(None, db_path)  # described from the files


# --- Files -------------------------------------------------------------------


def _stamp(file: Path, data: bytes) -> Dict[str, Any]:
    stat = file.stat()
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "mtime_ns": stat.st_mtime_ns,
        "size": stat.st_size,
    }


def write_file(file: Path, content: "str | bytes") -> None:
    """Write via a hidden temporary file and a rename, so a reader (or a
    sync tool) never sees half a file. Hidden names are skipped by scans.
    Text is written as UTF-8 with its newlines unchanged."""
    data = content.encode("utf-8") if isinstance(content, str) else content
    file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{file.name}.", suffix=".tmp", dir=file.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, file)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def normalized_links(entries: Any) -> List[Dict[str, str]]:
    """`x-kyo-links` entries as {rel, target}, dropping malformed ones."""
    out: List[Dict[str, str]] = []
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("target"):
            link = {
                "rel": str(entry.get("rel") or DEFAULT_RELATION),
                "target": str(entry["target"]),
            }
            if link not in out:
                out.append(link)
    return out


def render_concept(
    concept: OKFConcept,
    body: str,
    kyo_links: List[Dict[str, str]],
    path: str,
    titles: Dict[str, str],
) -> str:
    """A concept file: frontmatter (with `x-kyo-id` and `x-kyo-links`) and
    the body, plus the generated links section for typed links the body
    doesn't already make."""
    frontmatter = concept.to_frontmatter()
    frontmatter.pop(KYO_LINKS_KEY, None)
    frontmatter.pop(LEGACY_LINKS_KEY, None)
    links = normalized_links(kyo_links)
    if links:
        frontmatter[KYO_LINKS_KEY] = links
    body = strip_links_block(body) or concept.default_body()
    inline = {resolve_link(href, path) for href in body_link_targets(body)}
    block: List[str] = []
    for link in links:
        target = resolve_link(link["target"], path)
        if target is None or target in inline:
            continue
        inline.add(target)
        label = link_label(titles.get(target) or target)
        block.append(f"- {link['rel']}: [{label}]({relative_link(target, path)})")
    if block:
        body = append_links_block(body, block)
    return render_document(frontmatter, body)


def _file_identity(file: Path, path: str) -> Optional[str]:
    """The id an existing file would be indexed under, or None if it
    doesn't parse."""
    try:
        concept, _ = OKFConcept.from_markdown(file.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - any unreadable file has no identity
        return None
    return concept.id if is_valid_kyo_id(concept.id) else path_derived_id(path)


def _free_path(base: str, node_id: str, taken: Set[str], root: Path) -> str:
    """`base`, or a variant of it, that no other concept or file uses."""

    def free(candidate: str) -> bool:
        if candidate in taken or not is_valid_bundle_path(candidate):
            return False
        file = root / f"{candidate}.md"
        return not file.exists() or _file_identity(file, candidate) == node_id

    if free(base):
        return base
    candidate = f"{base}-{slugify(node_id)[-12:]}"
    suffix = 2
    while not free(candidate):
        candidate = f"{base}-{slugify(node_id)[-12:]}-{suffix}"
        suffix += 1
    return candidate


def _titles(rows: List[Dict[str, Any]]) -> Dict[str, str]:
    return {
        r["bundle_path"]: r.get("title") or "" for r in rows if r.get("bundle_path")
    }


# --- Refresh: files -> index -------------------------------------------------


def _write_unfiled(
    rows: List[Dict[str, Any]], root: Path, db_path: Optional[Path]
) -> int:
    """Write a file for every row that has none yet (a catalogue from before
    the bundle store, or a row written straight to the index)."""
    unfiled = [r for r in rows if not r.get("file_stamp")]
    if not unfiled:
        return 0
    taken = {
        r["bundle_path"] for r in rows if r.get("file_stamp") and r.get("bundle_path")
    }
    paths: Dict[str, str] = {}
    for row in sorted(unfiled, key=lambda r: r["id"]):
        stored = row.get("bundle_path")
        base = (
            stored
            if is_valid_bundle_path(stored)
            else suggested_path(row.get("type"), row.get("title"), row["id"])
        )
        paths[row["id"]] = _free_path(base, row["id"], taken, root)
        taken.add(paths[row["id"]])
    all_paths: Dict[str, str] = {
        r["id"]: r["bundle_path"] for r in rows if r.get("bundle_path")
    }
    all_paths.update(paths)
    titles = {
        all_paths[r["id"]]: r.get("title") or "" for r in rows if r["id"] in all_paths
    }

    for row in unfiled:
        full_row = db.get_concept_by_id(row["id"], db_path=db_path) or row
        path = paths[row["id"]]
        concept = OKFConcept.model_validate({**full_row, "bundle_path": path})
        body = full_row.get("body_text") or ""
        inline = {resolve_link(h, path) for h in body_link_targets(body)}
        links: List[Dict[str, str]] = normalized_links(full_row.get("file_links"))
        for link in db.get_links(row["id"], direction="out", db_path=db_path):
            target = all_paths.get(link["target_id"])
            if target is None:
                continue
            if link["relation_type"] == DEFAULT_RELATION and target in inline:
                continue  # the body's own link already says it (§6.1)
            entry = {"rel": link["relation_type"], "target": f"/{target}.md"}
            if entry not in links:
                links.append(entry)
        write_file(
            root / f"{path}.md", render_concept(concept, body, links, path, titles)
        )
        db.update_index_metadata(row["id"], {db.BUNDLE_PATH_KEY: path}, db_path=db_path)
    return len(unfiled)


def _path_fields(row: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The path fields (§6.2) of an indexed concept."""
    metadata = row.get("metadata") or {}
    return path_field_values(
        {
            "resource": (row.get("resource") or {}).get("uri"),
            "superseded_by": row.get("superseded_by"),
            "sources": row.get("sources") or [],
            **{k: metadata.get(k) for k in ("computation", "executor", "attester")},
        }
    )


def resolve_superseded(
    row: Dict[str, Any],
    rows_by_path: Dict[str, Any],
    db_path: Optional[Path] = None,
    root_fallback: Optional[bool] = None,
) -> Dict[str, Any]:
    """Follow `superseded_by` (§5.4) from a deprecated node to its
    replacement, through a chain of them; the node itself if there's none.
    Respects the bundle's declared okf_version (§6.2) for root fallback."""
    if root_fallback is None:
        root_fallback = allows_root_fallback(declared_version(bundle_dir(db_path)))
    seen = {row["id"]}
    while row.get("status") == "deprecated" and row.get("superseded_by"):
        target = resolve_path_field(
            str(row["superseded_by"]),
            row.get("bundle_path") or "",
            rows_by_path.__contains__,
            root_fallback,
        )
        nxt = rows_by_path.get(target) if target is not None else None
        if nxt is None or nxt["id"] in seen:
            break
        seen.add(nxt["id"])
        row = nxt
    return row


def unresolved_path_fields(
    row: Dict[str, Any], by_path: Dict[str, Any], fallback: bool
) -> List[str]:
    """`field: value` for each path field of a concept (other than
    `superseded_by`) that names a concept file the bundle doesn't have. A
    source on the machine's own disk isn't one of those."""
    folders = {path.split("/", 1)[0] for path in by_path if "/" in path}
    out = []
    for field, value in _path_fields(row):
        if field == "superseded_by" or is_host_path(value, folders):
            continue
        target = resolve_path_field(
            value, row["bundle_path"], by_path.__contains__, fallback
        )
        if target is not None and target not in by_path:
            out.append(f"{field}: {value}")
    return out


def _rebuild_links(
    db_path: Optional[Path], changed_ids: Optional[Set[str]] = None
) -> int:
    """Re-derive the link table from the files' bodies, their path fields
    (§6.4) and `x-kyo-links` inside one SQLite transaction.

    When `changed_ids` is given (an in-place edit where no concept path
    appeared, disappeared, or changed id), only those concepts' outgoing
    links are re-parsed and updated. Otherwise every concept is rebuilt.
    Returns how many links in the rebuilt concepts point at no concept
    (broken links are tolerated, §6.1)."""
    if changed_ids is not None:
        meta_rows = db.query_catalog(db_path=db_path, include_body=False)
        ids = {r["bundle_path"]: r["id"] for r in meta_rows if r.get("bundle_path")}
        rows = [
            row
            for cid in sorted(changed_ids)
            if (row := db.get_concept_by_id(cid, db_path=db_path)) is not None
        ]
    else:
        rows = db.query_catalog(db_path=db_path)
        ids = {r["bundle_path"]: r["id"] for r in rows if r.get("bundle_path")}
    fallback = allows_root_fallback(declared_version(bundle_dir(db_path)))
    broken = 0
    updates: Dict[str, List[Tuple[str, str]]] = {}
    for row in rows:
        path = row.get("bundle_path")
        if not path:
            continue
        links: Set[Tuple[str, str]] = set()
        targets = [
            (h, DEFAULT_RELATION) for h in body_link_targets(row.get("body_text") or "")
        ]
        targets += [
            (link["target"], link["rel"])
            for link in normalized_links(row.get("file_links"))
        ]
        for field, value in _path_fields(row):
            target = resolve_path_field(value, path, ids.__contains__, fallback)
            if target is not None and target != path:
                relation = PATH_FIELD_RELATIONS[field]
                if target in ids:
                    links.add((ids[target], relation))
                else:
                    broken += 1
        for href, rel in targets:
            target = resolve_link(href, path)
            if target is None:
                continue
            if target in ids:
                links.add((ids[target], rel))
            else:
                broken += 1
        updates[row["id"]] = sorted(links)
    db.replace_links(updates, db_path=db_path)
    return broken


def _record_bundle_root(root: Path, db_path: Optional[Path]) -> None:
    """Persist the bundle root beside the database only when missing or
    changed, avoiding disk writes on read-only refreshes."""
    record = _root_record(db_path)
    expected = f"{root}\n"
    if record.exists():
        try:
            if record.read_text(encoding="utf-8") == expected:
                return
        except OSError:
            pass
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(expected, encoding="utf-8")


def _root_record(db_path: Optional[Path]) -> Path:
    """The file beside the database naming the bundle it was indexed from."""
    path = Path(db_path) if db_path is not None else db.default_db_path()
    return path.expanduser().resolve().with_suffix(".bundle-root")


def version_record(db_path: Optional[Path] = None) -> Path:
    """The file beside the database naming the newest Kyo that has used it."""
    path = Path(db_path) if db_path is not None else db.default_db_path()
    return path.expanduser().resolve().with_suffix(".newest-version")


def newest_version(db_path: Optional[Path] = None) -> Optional[str]:
    try:
        recorded = version_record(db_path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return recorded if release_number(recorded) else None


def _record_version(db_path: Optional[Path]) -> None:
    newest = newest_version(db_path)
    if newest is None or release_number(VERSION) > release_number(newest):
        try:
            write_file(version_record(db_path), f"{VERSION}\n")
        except OSError:  # only a hint: never a reason to fail
            pass


def outdated(db_path: Optional[Path] = None) -> str:
    """One line if a newer Kyo than this process has used the catalogue,
    else "". A long-running process keeps the version it started with."""
    newest = newest_version(db_path)
    if newest is None or release_number(newest) <= release_number(VERSION):
        return ""
    return (
        f"this Kyo process runs {VERSION}, but {newest} has used the same "
        "catalogue. Restart it, and upgrade Kyo if that doesn't help."
    )


def _check_bundle_root(root: Path, db_path: Optional[Path]) -> None:
    """Refuse to refresh an index from a bundle other than its own.

    Refresh removes every row whose file is gone, so a wrong bundle
    directory (KYO_BUNDLE_DIR unset in a non-login shell falls back to an
    empty default) would drop the whole index and tombstone every synced
    memory for deletion. An index with no record yet (one from before this
    check) adopts the bundle it is refreshed from.
    """
    record = _root_record(db_path)
    if not record.exists():
        return
    recorded = record.read_text(encoding="utf-8").strip()
    if recorded and recorded != str(root):
        if root.is_dir() and any(root.iterdir()):
            hint = (
                "set KYO_BUNDLE_DIR back to it, or, if you moved the bundle "
                f"here, run `kyo-cli move_bundle {root}`"
            )
        else:
            hint = (
                f"{root} is missing or empty, so KYO_BUNDLE_DIR is probably out "
                f"of date: set it to {recorded}"
            )
        raise BundleMismatchError(
            f"this index was built from the bundle {recorded}, not {root}; {hint}"
        )


class BundleMismatchError(RuntimeError):
    """The bundle directory looks like a different store than the index's."""


class BundleMoveError(RuntimeError):
    """move_bundle refused: the target isn't free, or isn't this bundle."""


def move_bundle(
    new_dir: "str | Path", db_path: Optional[Path] = None
) -> Dict[str, Any]:
    """Point the index at a new bundle location, moving the folder if it
    hasn't been moved yet. The index keeps its rows, links and sync state:
    concept paths are relative to the bundle, so nothing is re-indexed.

    - The bundle is still at its old place and `new_dir` is missing or
      empty: the folder is moved there (across file systems too).
    - `new_dir` already holds the bundle (moved or copied by hand): it is
      adopted, provided it holds at least half of the indexed concept
      files, so a wrong or empty folder is never taken for the catalogue.
      A copy left at the old place is not touched.

    The old place is the one the index recorded (or the configured bundle,
    for an index with no record yet), so this works whatever
    KYO_BUNDLE_DIR says. Afterwards, KYO_BUNDLE_DIR must name `new_dir`
    wherever Kyo runs.
    """
    with locked(db_path):
        if move_journal(db_path).exists():
            raise InterruptedMove(
                "Refresh the original bundle to complete its pending move first."
            )
        target = Path(new_dir).expanduser().resolve()
        record = _root_record(db_path)
        recorded = record.read_text(encoding="utf-8").strip() if record.exists() else ""
        source = Path(recorded) if recorded else bundle_dir(db_path)
        report: Dict[str, Any] = {"from": str(source), "to": str(target)}
        if target == source:
            return {**report, "action": "unchanged"}
        filed = {
            r["bundle_path"]
            for r in db.query_catalog(db_path=db_path, include_body=False)
            if r.get("file_stamp") and r.get("bundle_path")
        }

        def has_files(root: Path) -> bool:
            return root.is_dir() and any(root.iterdir())

        if has_files(target):
            found = filed & {path for _, path in concept_files(target)}
            if len(found) * 2 < len(filed):
                raise BundleMoveError(
                    f"{target} holds {len(found)} of the catalogue's {len(filed)} "
                    "concept files, so it doesn't look like this bundle; nothing "
                    "was changed. Give an empty or missing folder to move the "
                    f"bundle from {source} there."
                )
            report.update(action="adopted", concepts=len(found))
            if has_files(source):
                report["note"] = (
                    f"{source} was left in place; remove it once you no longer need it"
                )
        elif has_files(source):
            if target.is_relative_to(source):
                raise BundleMoveError(f"can't move the bundle {source} into itself")
            if target.exists():
                target.rmdir()
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            report.update(action="moved", concepts=len(filed))
        else:
            raise BundleMoveError(
                f"there is no bundle to move: {source} and {target} are both "
                "missing or empty"
            )
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(f"{target}\n", encoding="utf-8")
        report["next"] = (
            f"Set KYO_BUNDLE_DIR={target} wherever Kyo runs (MCP client "
            "configs, shell profiles, services), then restart running servers."
        )
        return report


class MassRemovalError(RuntimeError):
    """A refresh would remove most of the catalogue because its files are
    gone, which looks like an unmounted or half-synced bundle rather than
    deliberate deletions."""


def _check_removals(vanished: List[str], filed: int, root: Path) -> None:
    """Refuse a refresh that would drop most of the catalogue at once.

    A file that's gone removes its node and tombstones its synced memories,
    which the next sync deletes from Hindsight and Mnemosyne for good. An
    unmounted drive leaves an empty directory at the same path, and a sync
    tool or a git checkout can leave a bundle half there, so mass
    disappearance is treated as a fault until confirmed with
    allow_mass_removal. Refused: two or more files gone that are more than
    half the catalogue (an emptied bundle included). A single file gone is
    always taken as a deliberate deletion.
    """
    count = len(vanished)
    if count < 2 or count * 2 <= filed:
        return
    sample = ", ".join(f"{p}.md" for p in sorted(vanished)[:5])
    more = f" and {count - 5} more" if count > 5 else ""
    raise MassRemovalError(
        f"{count} of {filed} concept files are gone from {root} ({sample}{more}); "
        "no node was removed. If the bundle is unmounted or still syncing, "
        "restore it. If you deleted them on purpose, run refresh_okf_bundle "
        "with allow_mass_removal=True (kyo-cli refresh --allow-mass-removal)."
    )


class InterruptedMove(RuntimeError):
    """An outside edit prevents automatic completion of a move."""


def move_journal(db_path: Optional[Path] = None) -> Path:
    return _lock_file(db_path).with_suffix(".move.json")


def _check_writable(path: str, root: Path) -> None:
    """Refuse a move, before its plan is saved, that _resume_move couldn't
    carry out: a saved plan holds up every refresh until it is finished."""
    file = root / f"{path}.md"
    if file.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
        raise ValueError(
            f"{file} is a symbolic link, which a move can't rewrite, so nothing "
            "was moved; replace it with a regular file first"
        )
    folder = file.parent
    while not folder.exists() and folder != root:
        folder = folder.parent
    if not folder.is_dir():
        raise ValueError(f"{folder} is a file, not a folder, so nothing was moved")
    if not os.access(folder, os.W_OK):
        raise ValueError(f"{folder} isn't writable, so nothing was moved")


def _resume_move(root: Path, db_path: Optional[Path], checked: bool = False) -> None:
    """Replay only unfinished writes. Never replace an intervening edit.

    `checked` is for a move that has just checked every file itself, and
    skips doing so again. Each is still read right before it's replaced."""
    journal = move_journal(db_path)
    if not journal.exists():
        return
    pending = json.loads(journal.read_text(encoding="utf-8"))
    if pending["bundle"] != str(root):
        raise InterruptedMove(f"Restore the original bundle before resuming {journal}")

    def unfinished(path: str, before: Optional[str], text: Optional[str]) -> bool:
        file = root / f"{path}.md"
        if (
            not is_valid_bundle_path(path)
            or file.is_symlink()
            or not file.resolve().is_relative_to(root.resolve())
        ):
            raise InterruptedMove(f"Cannot resume move at {file}")
        actual = (
            hashlib.sha256(file.read_bytes()).hexdigest() if file.exists() else None
        )
        after = hashlib.sha256(text.encode()).hexdigest() if text is not None else None
        if actual == after:
            return False
        if actual != before:
            raise InterruptedMove(
                f"{file} changed during a move. Save your edits separately and restore the expected version before retrying. Pending plan: {journal}"
            )
        return True

    operations = [op for op in pending["operations"] if checked or unfinished(*op)]
    if (
        len(operations)
        and operations[0][1] is None
        and not concept_file(pending["operations"][-1][0], db_path).exists()
    ):
        raise InterruptedMove(
            "Both move paths are missing. Restore the bundle before retrying."
        )
    untouched = len(operations) == len(pending["operations"])
    for path, before, text in operations:
        if unfinished(path, before, text):
            file = root / f"{path}.md"
            if text is None:
                remove_file(file, root)
            else:
                try:
                    write_file(file, text)
                except OSError:
                    # Nothing to finish: the move just failed.
                    if untouched and unfinished(path, before, text):
                        journal.unlink()
                    raise
            untouched = False
    if _lock_file(db_path) not in _actions:
        _record_outside_edits(db_path)
    journal.unlink()


def refresh(
    db_path: Optional[Path] = None, allow_mass_removal: bool = False
) -> Dict[str, Any]:
    """Bring the index in line with the bundle. Returns what changed, plus
    files that couldn't be indexed (`errors`) and identity conflicts
    (`warnings`).

    Raises MassRemovalError, changing nothing, if most of the catalogue's
    files are gone (see _check_removals), unless allow_mass_removal."""
    with locked(db_path):
        root = bundle_dir(db_path)
        _check_bundle_root(root, db_path)
        _record_version(db_path)
        _resume_move(root, db_path)
        root.mkdir(parents=True, exist_ok=True)
        report: Dict[str, Any] = {
            "bundle": str(root),
            "written": 0,
            "indexed": 0,
            "removed": 0,
            "unchanged": 0,
            "broken_links": 0,
            "pending_memory_deletions": 0,
            "errors": [],
            "warnings": [],
            "not_concepts": [],
        }
        rows = db.query_catalog(db_path=db_path, include_body=False)
        report["written"] = _write_unfiled(rows, root, db_path)
        if report["written"]:
            rows = db.query_catalog(db_path=db_path, include_body=False)

        by_path = {r["bundle_path"]: r for r in rows if r.get("bundle_path")}
        files = {path: file for file, path in concept_files(root)}

        changed: Dict[str, Tuple[Path, bytes]] = {}
        for path, file in files.items():
            row = by_path.get(path)
            stamp = (row or {}).get("file_stamp") or {}
            stat = file.stat()
            if (
                (row or {}).get("revision")
                and stamp.get("mtime_ns") == stat.st_mtime_ns
                and stamp.get("size") == stat.st_size
            ):
                report["unchanged"] += 1
                continue
            data = file.read_bytes()
            if row and stamp.get("sha256") == hashlib.sha256(data).hexdigest():
                values: Dict[str, Any] = {db.FILE_STAMP_KEY: _stamp(file, data)}
                if not row.get("revision"):
                    # Indexed before revisions were. Re-indexing would make
                    # every concept look updated just now.
                    full = db.get_concept_by_id(row["id"], db_path=db_path) or row
                    values[db.REVISION_KEY] = db.content_revision(
                        OKFConcept.model_validate(full), full.get("body_text") or ""
                    )
                db.update_index_metadata(row["id"], values, db_path=db_path)
                report["unchanged"] += 1
                continue
            changed[path] = (file, data)

        parsed: Dict[str, Tuple[OKFConcept, str, Path, bytes]] = {}
        for path, (file, data) in sorted(changed.items()):
            try:
                concept, body = OKFConcept.from_markdown(data.decode("utf-8"))
            except NotAConceptError as e:
                if path not in by_path:  # a README and the like (§3.2)
                    report["not_concepts"].append(f"{path}.md")
                    continue
                report["errors"].append(  # a concept mid-edit, most likely
                    {
                        "path": f"{path}.md",
                        "message": f"{e} (keeping the last indexed version)",
                    }
                )
                continue
            except Exception as e:  # noqa: BLE001 - reported per file
                message = str(e).splitlines()[0] if str(e) else type(e).__name__
                kept = " (keeping the last indexed version)" if path in by_path else ""
                report["errors"].append(
                    {"path": f"{path}.md", "message": message + kept}
                )
                continue
            parsed[path] = (concept, body, file, data)

        # Identity. Files that didn't change keep the ids they're indexed
        # under; changed files claim theirs in path order.
        claimed: Dict[str, str] = {
            r["id"]: p for p, r in by_path.items() if p in files and p not in parsed
        }
        reserved = set(claimed)
        reserved.update(c.id for c, *_ in parsed.values() if is_valid_kyo_id(c.id))
        ids: Dict[str, str] = {}
        for path, (concept, _, _, _) in sorted(parsed.items()):
            wanted = concept.id
            if is_valid_kyo_id(wanted) and claimed.get(wanted, path) == path:
                node_id = wanted
            else:
                node_id = available_id(path, reserved)
                reserved.add(node_id)
                if wanted:
                    reason = (
                        f"x-kyo-id {wanted!r} is already used by {claimed[wanted]}.md"
                        if wanted in claimed
                        else f"x-kyo-id {wanted!r} is not a valid id"
                    )
                    report["warnings"].append(
                        {
                            "path": f"{path}.md",
                            "message": f"{reason}; indexed as {node_id}",
                        }
                    )
            claimed[node_id] = path
            ids[path] = node_id

        # Remove concepts whose file is gone (unless the same id moved to
        # another file) or whose file now holds a different concept.
        removals: List[str] = []
        vanished: List[str] = []
        for path, row in by_path.items():
            gone = path not in files and row.get("file_stamp")
            replaced = path in ids and ids[path] != row["id"]
            if (gone or replaced) and row["id"] not in claimed:
                removals.append(row["id"])
                if gone:
                    vanished.append(path)
        if not allow_mass_removal:
            filed = sum(1 for r in by_path.values() if r.get("file_stamp"))
            _check_removals(vanished, filed, root)
        for node_id in removals:
            # Removed outside Kyo's delete tool, so its synced memories
            # (if any) still exist: leave a tombstone for the next sync.
            db.delete_concept(node_id, db_path=db_path, tombstone=True)
            report["removed"] += 1

        for path, (concept, body, file, data) in parsed.items():
            links = concept.metadata.get(KYO_LINKS_KEY)
            if links is None:
                links = concept.metadata.get(LEGACY_LINKS_KEY)
            stored = concept.model_copy(
                update={
                    "id": ids[path],
                    "bundle_path": path,
                    "metadata": {
                        k: v
                        for k, v in concept.metadata.items()
                        if k not in (KYO_LINKS_KEY, LEGACY_LINKS_KEY)
                    },
                }
            )
            try:
                db.create_concept(
                    stored.model_dump(mode="python"),
                    strip_links_block(body),
                    update_existing=True,
                    db_path=db_path,
                    merge_history=False,
                    file_stamp=_stamp(file, data),
                    file_links=normalized_links(links),
                )
            except Exception as e:  # noqa: BLE001 - one file mustn't stop the rest
                report["errors"].append(
                    {"path": f"{path}.md", "message": f"could not be indexed: {e}"}
                )
                continue
            report["indexed"] += 1

        if parsed or report["removed"] or report["written"]:
            # If no path appeared, vanished, or changed identity, only the
            # edited files' outgoing links can have changed.
            paths_changed = bool(
                report["removed"]
                or report["written"]
                or any(p not in by_path or ids[p] != by_path[p]["id"] for p in parsed)
            )
            scoped = None if paths_changed else {ids[p] for p in parsed}
            report["broken_links"] = _rebuild_links(db_path, changed_ids=scoped)
        report["pending_memory_deletions"] = len(db.list_pending_deletions(db_path))
        _record_bundle_root(root, db_path)
        changes = report["indexed"] or report["removed"] or report["written"]
        if changes and _lock_file(db_path) not in _actions:
            _record_outside_edits(db_path)
        return report


def _index_written_file(
    file: Path,
    path: str,
    node_id: str,
    db_path: Optional[Path],
) -> None:
    """Index a single concept file Kyo just wrote, avoiding a full bundle
    directory scan."""
    data = file.read_bytes()
    concept, body = OKFConcept.from_markdown(data.decode("utf-8"))
    links = concept.metadata.get(KYO_LINKS_KEY)
    if links is None:
        links = concept.metadata.get(LEGACY_LINKS_KEY)
    stored = concept.model_copy(
        update={
            "id": node_id,
            "bundle_path": path,
            "metadata": {
                k: v
                for k, v in concept.metadata.items()
                if k not in (KYO_LINKS_KEY, LEGACY_LINKS_KEY)
            },
        }
    )
    db.create_concept(
        stored.model_dump(mode="python"),
        strip_links_block(body),
        update_existing=True,
        db_path=db_path,
        merge_history=False,
        file_stamp=_stamp(file, data),
        file_links=normalized_links(links),
    )


# --- Writes: change a file, then re-index it ---------------------------------


def check_revision(row: Dict[str, Any], expected: Optional[str]) -> None:
    actual = (row.get("file_stamp") or {}).get("sha256")
    if expected is not None and expected != actual:
        raise ValueError(
            f"Revision conflict for {row['id']}. Read the node again before retrying."
        )


def _check_file(row: Dict[str, Any], db_path: Optional[Path]) -> None:
    stamp = row.get("file_stamp")
    if stamp:
        file = concept_file(row["bundle_path"], db_path)
        if (
            not file.is_file()
            or hashlib.sha256(file.read_bytes()).hexdigest() != stamp["sha256"]
        ):
            raise ValueError(
                f"{file} differs from the index. Finish editing and refresh before retrying."
            )


def check_delete(concept_id: str, db_path: Optional[Path] = None) -> None:
    with locked(db_path):
        refresh(db_path)
        target = db.get_concept_by_id(concept_id, db_path=db_path)
        if not target:
            return
        _check_file(target, db_path)
        for row in db.query_catalog(db_path=db_path, include_body=False):
            if any(
                resolve_link(link["target"], row["bundle_path"])
                == target["bundle_path"]
                for link in normalized_links(row.get("file_links"))
            ):
                _check_file(row, db_path)


def save_concept(
    concept_dict: Dict[str, Any],
    body: Optional[str] = None,
    create: bool = False,
    merge_history: bool = True,
    kyo_links: Optional[List[Dict[str, str]]] = None,
    db_path: Optional[Path] = None,
    _refresh: bool = True,
) -> Dict[str, Any]:
    """Create or replace a concept by writing its file, then index it.

    With create=True an existing id raises ConceptExistsError. On a
    replace, verification history is merged (unless merge_history=False),
    the file keeps its path, and `body` / `kyo_links` default to the current ones.
    Returns the indexed concept.
    """
    with locked(db_path):
        if _refresh:
            refresh(db_path)
        concept = OKFConcept.model_validate(concept_dict)
        if not concept.id:
            raise ValueError("Concept id is required")
        if not is_valid_kyo_id(concept.id):
            # Refresh would index the file under a path-derived id instead,
            # so this id would never be found again.
            raise ValueError(f"Invalid concept id {concept.id!r}")
        node_id: str = concept.id
        existing = db.get_concept_by_id(node_id, db_path=db_path)
        if existing and create:
            raise db.ConceptExistsError(f"Concept {concept.id} already exists")

        if existing:
            _check_file(existing, db_path)
        if existing and merge_history:
            history = [
                {k: v for k, v in entry.items() if v is not None}
                for entry in existing.get("verified") or []
            ]
            for entry in concept.verified or []:
                dumped = entry.model_dump(exclude_none=True)
                if dumped not in history:
                    history.append(dumped)
            concept = OKFConcept.model_validate(
                {**concept.model_dump(mode="python"), "verified": history}
            )
        text_body: str = (
            body if body is not None else (existing or {}).get("body_text") or ""
        )
        links: List[Dict[str, str]] = (
            kyo_links
            if kyo_links is not None
            else (existing or {}).get("file_links") or []
        )

        rows = db.query_catalog(db_path=db_path, include_body=False)
        root = bundle_dir(db_path)
        old_path = (existing or {}).get("bundle_path")
        path = old_path
        if not path:
            taken = {r["bundle_path"] for r in rows if r.get("bundle_path")}
            base = (
                concept.bundle_path
                if is_valid_bundle_path(concept.bundle_path)
                else suggested_path(concept.type, concept.title, node_id)
            )
            path = _free_path(base, node_id, taken, root)
        concept = concept.model_copy(update={"bundle_path": path})

        begin_action(
            f"{'Update' if existing else 'Create'} {concept.title or path} ({node_id})",
            db_path,
        )
        file = root / f"{path}.md"
        text = render_concept(concept, text_body, links, path, _titles(rows))
        write_file(file, text)
        _index_written_file(file, path, node_id, db_path)
        scoped = {node_id} if old_path == path else None
        _rebuild_links(db_path, changed_ids=scoped)
        _record_bundle_root(root, db_path)
        saved = db.get_concept_by_id(node_id, db_path=db_path)
        if saved is None:
            raise RuntimeError(f"{node_id} was written but is not in the index")
        return saved


def remove_file(file: Path, root: Path) -> None:
    """Delete a concept file, and the folders it leaves empty below the
    bundle's root."""
    file.unlink(missing_ok=True)
    folder = file.parent
    while folder != root and root in folder.parents:
        try:
            folder.rmdir()  # only succeeds when empty
        except OSError:
            break
        folder = folder.parent


def moved_path_fields(
    row: Dict[str, Any],
    from_old: str,
    from_new: str,
    remap,
    exists_old,
    exists_new,
    fallback: bool,
) -> Dict[str, Any]:
    """The path fields (§6.2) of an indexed concept that a move changes, as
    the concept fields to update."""

    def moved(value: Any) -> Any:
        if not isinstance(value, str) or not value.strip():
            return value
        return rewrite_path_field(
            value, from_old, from_new, remap, exists_old, exists_new, fallback
        )

    out: Dict[str, Any] = {}
    if moved(row.get("superseded_by")) != row.get("superseded_by"):
        out["superseded_by"] = moved(row["superseded_by"])
    resource = row.get("resource")
    if isinstance(resource, dict) and moved(resource.get("uri")) != resource.get("uri"):
        out["resource"] = {**resource, "uri": moved(resource["uri"])}
    sources = row.get("sources") or []
    new_sources = [
        {**s, "resource": moved(s.get("resource"))} if isinstance(s, dict) else s
        for s in sources
    ]
    if new_sources != sources:
        out["sources"] = new_sources
    metadata = dict(row.get("metadata") or {})
    new_metadata = dict(metadata)
    new_metadata["computation"] = moved(metadata.get("computation"))
    for key in ("executor", "attester"):
        value = metadata.get(key)
        if isinstance(value, dict) and "resource" in value:
            new_metadata[key] = {**value, "resource": moved(value["resource"])}
    if "computation" not in metadata:
        new_metadata.pop("computation")
    if new_metadata != metadata:
        out["metadata"] = new_metadata
    return out


def move_concept(
    concept_id: str, new_path: Optional[str] = None, db_path: Optional[Path] = None
) -> Dict[str, Any]:
    """Move a concept's file, and rewrite every reference to it.

    With no `new_path` it moves to the path its type and title suggest
    (`<type>/<title>`, or a variant of it if that is taken), which is what a
    retitled or retyped concept would get if it were new. Every inline link,
    `x-kyo-links` entry and path field (§6) that reached the old path is
    rewritten to reach the new one, in the same absolute or relative form,
    and the moved file's own relative links are rewritten for its new
    folder. Its id stays. Returns {"from", "to", "updated", "skipped"}: the
    old and new paths, the ids of the other concepts whose files changed,
    and those whose references couldn't be rewritten because their file
    doesn't parse just now (rewriting would replace it with its last
    indexed version and lose the edit in progress).

    Every rewrite is worked out and validated before anything is written,
    so a concept that can't be rewritten stops the move with nothing
    changed. Raises KeyError for an unknown id and ValueError for an
    invalid or taken path, for one that differs from the current path only
    in letter case (on a case-insensitive file system that is the same
    file), and when the concept's own file doesn't parse."""
    with locked(db_path):
        failed = {error["path"] for error in refresh(db_path)["errors"]}

        def unparsed(path: str) -> bool:
            """Only files the refresh couldn't index are worth parsing again."""
            return (
                f"{path}.md" in failed
                and _file_identity(concept_file(path, db_path), path) is None
            )

        row = db.get_concept_by_id(concept_id, db_path=db_path)
        if row is None:
            raise KeyError(f"Concept {concept_id} not found")
        old: str = row["bundle_path"]
        rows = db.query_catalog(db_path=db_path)
        root = bundle_dir(db_path)
        taken = {
            r["bundle_path"]
            for r in rows
            if r.get("bundle_path") and r["id"] != concept_id
        }
        if new_path is None:
            base = suggested_path(row.get("type"), row.get("title"), concept_id)
            if base.lower() == old.lower():
                new = old
            else:
                new = _free_path(base, concept_id, taken, root)
        else:
            new = new_path.strip().removeprefix("/").removesuffix(".md")
            if not is_valid_bundle_path(new) or any(ch.isspace() for ch in new):
                raise ValueError(
                    f"{new_path!r} is not a valid concept path (no spaces, no "
                    "'..', no hidden or reserved names)"
                )
            file = root / f"{new}.md"
            if new in taken or (
                new.lower() != old.lower()
                and file.exists()
                and _file_identity(file, new) != concept_id
            ):
                raise ValueError(f"{new}.md is already taken")
        if new == old:
            return {"from": old, "to": new, "updated": [], "skipped": []}
        if new.lower() == old.lower():
            raise ValueError(
                f"{new} differs from {old} only in letter case, which is the same "
                "file on a case-insensitive file system; rename it by hand"
            )
        if unparsed(old):
            raise ValueError(
                f"{old}.md doesn't parse just now; fix it before moving it"
            )

        paths_old = {r["bundle_path"] for r in rows if r.get("bundle_path")}
        paths_new = (paths_old - {old}) | {new}
        fallback = allows_root_fallback(declared_version(root))

        def remap(path: str) -> str:
            return new if path == old else path

        def moved(
            r: Dict[str, Any],
        ) -> Tuple[bool, str, List[Dict[str, str]], Dict[str, Any]]:
            src_old = r["bundle_path"]
            src_new = remap(src_old)
            body = r.get("body_text") or ""
            new_body = rewrite_body_links(body, src_old, src_new, remap)
            links = normalized_links(r.get("file_links"))
            new_links = [
                {
                    **link,
                    "target": rewrite_link(link["target"], src_old, src_new, remap),
                }
                for link in links
            ]
            fields = moved_path_fields(
                r,
                src_old,
                src_new,
                remap,
                paths_old.__contains__,
                paths_new.__contains__,
                fallback,
            )
            changed = new_body != body or new_links != links or bool(fields)
            return changed, new_body, new_links, fields

        # Work out and validate every rewrite first, so a concept that can't
        # be rewritten stops the move before any file changes.
        _, body, links, fields = moved(row)
        plan: List[Tuple[Dict[str, Any], str, List[Dict[str, str]]]] = []
        skipped: List[str] = []
        for other in rows:
            path = other.get("bundle_path")
            if other["id"] == concept_id or not path:
                continue
            changed, other_body, other_links, other_fields = moved(other)
            if not changed:
                continue
            if unparsed(path):
                skipped.append(other["id"])
                continue
            plan.append(({**other, **other_fields}, other_body, other_links))
        for concept_dict, _, _ in [({**row, **fields}, body, links), *plan]:
            try:
                OKFConcept.model_validate(concept_dict)
            except ValueError as e:
                raise ValueError(
                    f"{concept_dict['id']} can't be rewritten, so nothing was "
                    f"moved: {e}"
                ) from e

        titles = _titles(rows)
        titles[new] = titles.pop(old)
        operations = []
        for item, text, refs in [({**row, **fields}, body, links), *plan]:
            destination = new if item["id"] == concept_id else item["bundle_path"]
            _check_writable(destination, root)
            concept = OKFConcept.model_validate(item)
            reviews = carry_reviews(
                item.get("verified"),
                item.get("revision"),
                db.content_revision(concept, text),
            )
            concept = OKFConcept.model_validate({**item, "verified": reviews})
            content = render_concept(concept, text, refs, destination, titles)
            operations.append(
                [
                    destination,
                    None if destination == new else item["file_stamp"]["sha256"],
                    content,
                ]
            )
        _check_writable(old, root)
        operations.append([old, row["file_stamp"]["sha256"], None])
        message = f"Move {old} to {new} ({concept_id})"
        if concept_file(new, db_path).exists():
            raise ValueError(f"{new}.md is already taken")
        begin_action(message, db_path)
        # Last thing before the plan is saved, so an edit made meanwhile
        # stops the move with nothing changed.
        for item in [row, *(concept_dict for concept_dict, _, _ in plan)]:
            _check_file(item, db_path)
        write_file(
            move_journal(db_path),
            json.dumps(
                {"bundle": str(root), "message": message, "operations": operations}
            ),
        )
        _resume_move(root, db_path, checked=True)
        refresh(db_path)
        updated = [concept_dict["id"] for concept_dict, _, _ in plan]
        return {"from": old, "to": new, "updated": updated, "skipped": skipped}


def update_concept(
    concept_id: str,
    changes: Dict[str, Any],
    body: Optional[str] = None,
    db_path: Optional[Path] = None,
    *,
    expected_revision: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Apply a partial update. Returns the updated concept, or None if it
    doesn't exist. No changes and no body just marks it recently used."""
    with locked(db_path):
        refresh(db_path)
        current = db.get_concept_by_id(concept_id, db_path=db_path)
        if current is None:
            return None
        check_revision(current, expected_revision)
        if not changes and body is None:
            db.touch_concept(concept_id, db_path=db_path)
            return db.get_concept_by_id(concept_id, db_path=db_path)
        merged = {**current, **changes, "id": concept_id}
        return save_concept(merged, body, db_path=db_path, _refresh=False)


def settle_conflicts(
    concept_id: str,
    changes: Optional[Dict[str, Any]] = None,
    body: Optional[str] = None,
    db_path: Optional[Path] = None,
    *,
    expected_revision: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """update_concept, also removing what a sync merge left to settle."""
    with locked(db_path):
        refresh(db_path)
        current = db.get_concept_by_id(concept_id, db_path=db_path)
        if current is None:
            return None
        check_revision(current, expected_revision)
        metadata = dict(current.get("metadata") or {})
        metadata.pop(KYO_CONFLICTS_KEY, None)
        merged = {**current, **(changes or {}), "metadata": metadata, "id": concept_id}
        begin_action(
            f"Settle conflicts in {current.get('title')} ({concept_id})", db_path
        )
        return save_concept(merged, body, db_path=db_path, _refresh=False)


def verify_concept(
    concept_id: str,
    event: Dict[str, Any],
    db_path: Optional[Path] = None,
    *,
    expected_revision: Optional[str] = None,
) -> bool:
    """Record a human verification event (§5.2). `by` may be given bare
    ("alice") or already prefixed ("human:alice")."""
    with locked(db_path):
        refresh(db_path)
        current = db.get_concept_by_id(concept_id, db_path=db_path)
        if current is None:
            return False
        actor = str(event.get("by", "")).removeprefix("human:")
        revision = current.get("revision")
        if expected_revision is not None and revision != expected_revision:
            raise ValueError(
                "The concept changed during review. Read it again before confirming."
            )
        entry = {**event, "by": f"human:{actor}", "x-kyo-revision": revision}
        begin_action(f"Review {current.get('title')} ({concept_id})", db_path)
        save_concept({**current, "verified": [entry]}, db_path=db_path, _refresh=False)
        return True


def delete_concept(
    concept_id: str, tombstone: bool = True, db_path: Optional[Path] = None
) -> bool:
    """Delete a concept's file, and the typed links other files hold to it.
    Inline links to it in other bodies are text and stay, as broken links
    (tolerated, §6.1). Returns False if it didn't exist.

    tombstone=True (the default) records that its synced memories, if any,
    still need removing (see database.delete_concept). Pass False when they
    were already removed, or are deliberately being kept.
    """
    with locked(db_path):
        refresh(db_path)
        row = db.get_concept_by_id(concept_id, db_path=db_path)
        if row is None:
            return False
        path = row.get("bundle_path")
        check_delete(concept_id, db_path)
        begin_action(f"Delete {row.get('title')} ({concept_id})", db_path)
        for source in db.query_catalog(db_path=db_path, include_body=False):
            links = normalized_links(source.get("file_links"))
            if source["id"] == concept_id or not source.get("bundle_path"):
                continue
            kept = [
                link
                for link in links
                if resolve_link(link["target"], source["bundle_path"]) != path
            ]
            if kept != links:
                full_source = db.get_concept_by_id(source["id"], db_path=db_path)
                if full_source is not None:
                    save_concept(
                        full_source, kyo_links=kept, db_path=db_path, _refresh=False
                    )
        if path:
            concept_file(path, db_path).unlink(missing_ok=True)
        # Remove the row here, with the caller's tombstone choice, so no
        # subsequent refresh sees a vanished file and tombstones it anyway.
        db.delete_concept(concept_id, db_path=db_path, tombstone=tombstone)
        _rebuild_links(db_path)
        return True


def link_entries(
    links: List[Tuple[str, str]], db_path: Optional[Path] = None
) -> List[Dict[str, str]]:
    """`x-kyo-links` entries for (target id, relation) pairs. Raises KeyError
    if a target is unknown. Call it under the lock, after a refresh, so the
    paths still hold when they are written."""
    rows = {i: db.get_concept_by_id(i, db_path=db_path) for i, _ in links}
    missing = [i for i, row in rows.items() if row is None]
    if missing:
        raise KeyError(f"Concept(s) not found: {', '.join(missing)}")
    return normalized_links(
        [
            {"rel": relation, "target": f"/{row['bundle_path']}.md"}
            for i, relation in links
            if (row := rows[i])
        ]
    )


def add_link(
    source_id: str, target_id: str, relation: str, db_path: Optional[Path] = None
) -> None:
    """Add a typed link: an `x-kyo-links` entry in the source's file."""
    with locked(db_path):
        refresh(db_path)
        source = db.get_concept_by_id(source_id, db_path=db_path)
        target = db.get_concept_by_id(target_id, db_path=db_path)
        missing = [i for i, c in ((source_id, source), (target_id, target)) if not c]
        if missing or source is None or target is None:
            raise KeyError(f"Concept(s) not found: {', '.join(missing)}")
        links = normalized_links(source.get("file_links"))
        entry = {"rel": relation, "target": f"/{target['bundle_path']}.md"}
        if entry not in links:
            begin_action(f"Link {source_id} to {target_id} ({relation})", db_path)
            save_concept(
                source, kyo_links=links + [entry], db_path=db_path, _refresh=False
            )


def remove_link(
    source_id: str,
    target_id: str,
    relation: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Tuple[int, bool]:
    """Remove typed links from source to target (only `relation` if given).
    Returns (how many were removed, whether the source's body still links
    to the target): a body link is text, so only an edit removes it."""
    with locked(db_path):
        refresh(db_path)
        source = db.get_concept_by_id(source_id, db_path=db_path)
        target = db.get_concept_by_id(target_id, db_path=db_path)
        if not source or not target:
            return 0, False
        src, tgt = source["bundle_path"], target["bundle_path"]
        links = normalized_links(source.get("file_links"))
        kept = [
            link
            for link in links
            if resolve_link(link["target"], src) != tgt
            or (relation is not None and link["rel"] != relation)
        ]
        if kept != links:
            begin_action(f"Unlink {source_id} from {target_id}", db_path)
            save_concept(source, kyo_links=kept, db_path=db_path, _refresh=False)
        inline = tgt in {
            resolve_link(h, src)
            for h in body_link_targets(source.get("body_text") or "")
        } and relation in (None, DEFAULT_RELATION)
        return len(links) - len(kept), inline


def read_concept_file(concept_id: str, db_path: Optional[Path] = None) -> Optional[str]:
    """The concept's file, exactly as stored, or None."""
    row = db.get_concept_by_id(concept_id, db_path=db_path)
    if not row or not row.get("bundle_path"):
        return None
    file = concept_file(row["bundle_path"], db_path)
    return file.read_text(encoding="utf-8") if file.exists() else None


__all__ = [
    "BundleMismatchError",
    "BundleMoveError",
    "MassRemovalError",
    "locked",
    "bundle_dir",
    "concept_file",
    "refresh",
    "save_concept",
    "update_concept",
    "verify_concept",
    "delete_concept",
    "add_link",
    "remove_link",
    "read_concept_file",
    "resolve_superseded",
    "write_file",
    "render_concept",
]
