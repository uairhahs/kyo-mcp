"""What changed in the catalogue since a date, one entry for each concept."""

import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from kyo_mcp import database as db
from kyo_mcp import history, merge, sync
from kyo_mcp.bundle_format import path_derived_id, strip_links_block
from kyo_mcp.common import parse_instant
from kyo_mcp.okf_schema import OKFConcept

_BATCH = 64  # blobs read at a time, so a long history isn't all in memory


class _Version(NamedTuple):
    """What one version of a file says, as far as a summary needs it."""

    id: str
    title: str
    path: str
    status: str
    tags: Tuple[str, ...]
    content: Tuple[str, ...]  # type, description and body


class _Commit(NamedTuple):
    id: str
    at: datetime.datetime
    root: bool
    files: List[Tuple[str, str, str]]  # path, blob before, blob after


def _version(concept: OKFConcept, body: str, path: str) -> _Version:
    return _Version(
        concept.id or path_derived_id(path),
        concept.title or path,
        path,
        concept.status or "stable",
        tuple(concept.tags or ()),
        (concept.type, concept.description or "", body.rstrip("\n")),
    )


def _parse_since(since: str) -> datetime.datetime:
    """A date means midnight here, where the user is; a date-time says."""
    at = parse_instant(since)
    if at is None:
        raise ValueError(
            f"--since {since!r} is not a date (2026-01-31) or a date-time with an "
            "offset (2026-01-31T09:00:00Z)"
        )
    if "T" not in since.upper():
        return datetime.datetime.fromisoformat(since.strip()).astimezone()
    return at


def _commits(repo: "sync._Repo") -> Iterator[_Commit]:
    """Every commit, oldest first, with the concept files it touched. For a
    merge (`-c`), only files that differ from both sides: the rest is in the
    commits it merged."""
    raw = repo.run(
        "log",
        "--reverse",
        "--date-order",
        "--raw",
        "-c",
        "--no-renames",
        "--no-abbrev",
        "-z",
        "--format=%x1e%H%x1f%ct%x1f%P",
        "HEAD",
    )
    commit: Optional[_Commit] = None
    tokens = iter(raw.split(b"\0"))
    for token in tokens:
        token = token.lstrip(b"\n")
        if token.startswith(b"\x1e"):
            if commit:
                yield commit
            name, at, parents = token[1:].decode("ascii").split("\x1f")
            when = datetime.datetime.fromtimestamp(int(at), datetime.UTC)
            commit = _Commit(name, when, not parents, [])
        elif token.startswith(b":"):
            # One colon for each parent, then a mode and a blob for each
            # parent and the result, and the kind of change.
            path = next(tokens).decode("utf-8", "replace")
            sides = len(token) - len(token.lstrip(b":")) + 1
            blobs = token.lstrip(b":").decode("ascii").split()[sides : 2 * sides]
            if commit and merge._is_concept_path(path):
                name = path.removesuffix(".md")
                commit.files.append((name, blobs[0], blobs[-1]))
    if commit:
        yield commit


def _read(
    repo: "sync._Repo", wanted: Set[Tuple[str, str]]
) -> Dict[Tuple[str, str], _Version]:
    """The readable ones of these (path, blob) pairs."""
    paths: Dict[str, List[str]] = {}
    for path, blob in wanted:
        paths.setdefault(blob, []).append(path)
    blobs = sorted(paths)
    found: Dict[Tuple[str, str], _Version] = {}
    for start in range(0, len(blobs), _BATCH):
        batch = [blob.encode("ascii") for blob in blobs[start : start + _BATCH]]
        for blob, data in repo.objects(batch).items():
            try:
                concept, body = OKFConcept.from_markdown(data.decode("utf-8"))
            except Exception:  # noqa: BLE001 - a draft saved half-written
                continue
            for path in paths[blob.decode("ascii")]:
                found[path, blob.decode("ascii")] = _version(
                    concept, strip_links_block(body), path
                )
    return found


class _Story:
    """One concept's versions, in the order they were recorded."""

    def __init__(self) -> None:
        self.first: Optional[_Version] = None
        self.last: Optional[_Version] = None
        self.existed = False
        self.tags: Set[str] = set()
        self.commits: List[_Commit] = []

    def add(
        self,
        commit: _Commit,
        before: Optional[_Version],
        after: Optional[_Version],
        existed: bool,
    ) -> None:
        if not self.commits:
            self.first, self.existed = before, existed
        self.commits.append(commit)
        self.last = after or before or self.last
        for version in (before, after):
            self.tags.update(version.tags if version else ())


def _follow(
    commit: _Commit,
    versions: Dict[Tuple[str, str], _Version],
    stories: Dict[str, _Story],
) -> None:
    """Add a commit to the stories of the concepts it touched. A concept is
    known by its id, so a file gone from one path and new at another is one
    concept that moved."""
    sides: Dict[str, List[Optional[_Version]]] = {}
    existed: Set[str] = set()
    for path, old, new in commit.files:
        before, after = versions.get((path, old)), versions.get((path, new))
        if before:
            sides.setdefault(before.id, [None, None])[0] = before
            existed.add(before.id)
        if after:
            sides.setdefault(after.id, [None, None])[1] = after
            if not before and old.strip("0"):  # was there, but unreadable
                existed.add(after.id)
    for node_id, (before, after) in sides.items():
        story = stories.setdefault(node_id, _Story())
        story.add(commit, before, after, node_id in existed)


def _entry(node_id: str, story: _Story, db_path: Optional[Path]) -> Dict[str, Any]:
    """What came of it all, comparing the concept then with it now."""
    row = db.get_concept_by_id(node_id, db_path=db_path)
    now = story.last
    if row:
        now = _version(
            OKFConcept.model_validate(row),
            row.get("body_text") or "",
            row["bundle_path"],
        )
    assert now is not None  # a story starts with a version
    first = story.first
    changes = [] if story.existed else ["created"]
    entry: Dict[str, Any] = {"id": node_id, "title": now.title, "path": now.path}
    if first and first.title != now.title:
        changes.append("renamed")
        entry["previous_title"] = first.title
    if first and first.path != now.path:
        changes.append("moved")
        entry["previous_path"] = first.path
    if now.status == "deprecated" and (first is None or first.status != "deprecated"):
        changes.append("retired")
    if first and first.status == "deprecated" and now.status != "deprecated":
        changes.append("reinstated")
    if first and first.content != now.content:
        changes.append("edited")
    if row is None:
        changes.append("deleted")
    return {
        **entry,
        # Tags, links, sources, a review; or edits that were undone.
        "changes": changes or ["details"],
        "last_change": story.commits[-1].at.astimezone().isoformat(),
        "commits": [c.id[:12] for c in reversed(story.commits)],
    }


def changes_since(
    since: Optional[str] = None,
    tags: Optional[List[str]] = None,
    limit: int = 20,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """The concepts that changed since a date, latest first. With tags, those
    that have had every one of them in that time, so a deleted concept, or one
    that lost the tag, is still found."""
    start = _parse_since(since) if since else None
    repo = sync._Repo(db_path, interactive=False)
    if not repo.path.is_dir():
        raise history.HistoryError(
            "there is no history yet; run `kyo-cli history init`"
        )
    commits = list(_commits(repo))
    began = min(c.at for c in commits)
    # The first commit records what was already there, not a change.
    commits = [c for c in commits if not c.root and (not start or c.at >= start)]
    versions = _read(
        repo,
        {
            (path, blob)
            for commit in commits
            for path, *blobs in commit.files
            for blob in blobs
            if blob.strip("0")
        },
    )
    stories: Dict[str, _Story] = {}
    for commit in commits:
        _follow(commit, versions, stories)
    required = set(tags or [])
    for node_id, story in list(stories.items()):
        row = db.get_concept_by_id(node_id, db_path=db_path) if required else None
        if not required <= story.tags | set((row or {}).get("tags") or []):
            del stories[node_id]
    # By place in the history: commits made in the same second still have one.
    order = {commit.id: n for n, commit in enumerate(commits)}
    latest = sorted(
        stories.items(), key=lambda s: order[s[1].commits[-1].id], reverse=True
    )
    result: Dict[str, Any] = {
        "since": (start or began).astimezone().isoformat(),
        "total": len(latest),
        "concepts": [_entry(i, s, db_path) for i, s in latest[: max(limit, 1)]],
    }
    if start and began > start:
        result["note"] = (
            f"The history only starts at {began.astimezone().isoformat()}; "
            "earlier changes weren't recorded."
        )
    return result
