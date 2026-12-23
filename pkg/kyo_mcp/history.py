"""An optional git history of the bundle: one commit for each write.

The repository sits beside the database (`history.git`), and the bundle is
only its working tree. Nothing is added to the bundle, because the bundle
is often a synced folder: two devices writing one synced `.git` corrupt it,
and a sync that rolls the bundle back would roll its history back too. So
each device keeps its own repository. Devices exchange commits through a
git remote (sync.py). Without one, another device's writes arrive as changed
files, like an editor's, and what was done is read from the files (_describe).

It is on when the repository exists (`kyo-cli history init`). The store
decides when to commit (store.begin_action). A failure here never fails
the write it follows: the file is already saved, and the next commit picks
it up.
"""

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import yaml
from kyo_mcp.bundle_format import RESERVED_FILENAMES, one_line
from kyo_mcp.okf_schema import parse_frontmatter

REPOSITORY = "history.git"
# For found changes that can't be described (_describe).
FOUND_CHANGES = "Changes from another device or editor"
_FOUND_NOTE = "Found in the files: from another device, a sync tool or an editor."
_MAX_LISTED = 50
DEVICE_FILE = "kyo-device"  # this device's label in commits, set by sync

_log = logging.getLogger(__name__)

# The user's own git setup must not change what is recorded, or stop it: no
# hooks, signing prompts, newline conversion or global ignore file.
_CONFIG = {
    "user.name": "Kyo",
    "user.email": "kyo@localhost",
    "commit.gpgSign": "false",
    "core.autocrlf": "false",
    "core.quotePath": "false",
    # Sync tools drop the executable flag; a note that lost it isn't edited.
    "core.fileMode": "false",
}


class HistoryError(RuntimeError):
    """The history can't be created or read."""


def git(
    repo: Path,
    bundle: Path,
    *args: str,
    stdin: Optional[bytes] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: float = 60,
) -> "subprocess.CompletedProcess[bytes]":
    """Run git on the history. `env` adds to the environment."""
    # GIT_DIR, GIT_INDEX_FILE and the like are set when Kyo runs under a git
    # hook, and would point these commands at another repository.
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    # Paths that don't exist switch these two off. Not os.devnull: git on
    # Windows can't read `nul` as an ignore file.
    settings = {
        **_CONFIG,
        "core.hooksPath": str(repo / "no-hooks"),
        "core.excludesFile": str(repo / "no-excludes"),
    }
    try:
        device = (repo / DEVICE_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        device = ""
    if device:
        settings["user.name"] = f"Kyo ({device})"
    config = [part for k, v in settings.items() for part in ("-c", f"{k}={v}")]
    return subprocess.run(
        ["git", *config, f"--git-dir={repo}", f"--work-tree={bundle}", *args],
        cwd=bundle,
        env={**clean, "LC_ALL": "C", **(env or {})},
        input=stdin or b"",  # never the MCP server's own stdin, its protocol
        capture_output=True,
        timeout=timeout,
    )


def run(repo: Path, bundle: Path, *args: str, **options: Any) -> bytes:
    """git's output. Raises HistoryError if it fails."""
    try:
        done = git(repo, bundle, *args, **options)
    except (OSError, subprocess.SubprocessError) as e:
        raise HistoryError(f"git {args[0]}: {e}") from e
    if done.returncode:
        reason = (
            done.stderr.decode("utf-8", "replace").strip()
            or f"exit status {done.returncode}"
        )
        raise HistoryError(f"git {args[0]}: {reason}")
    return done.stdout


def _run(repo: Path, bundle: Path, *args: str) -> str:
    return run(repo, bundle, *args).decode("utf-8", "replace")


def _untrack_links(repo: Path, bundle: Path) -> None:
    """Leave symbolic links and nested repositories out of the history: they
    point at something on this machine, and could lead another device's
    writes out of its bundle."""
    entries = run(repo, bundle, "ls-files", "--stage", "-z").split(b"\0")
    links = [e.split(b"\t", 1)[1] for e in entries if e and not e.startswith(b"100")]
    if links:
        paths = b"".join(path + b"\0" for path in links)
        run(
            repo, bundle, "update-index", "-z", "--force-remove", "--stdin", stdin=paths
        )


class _Version(NamedTuple):
    """One side of a changed file: what it holds, and what to call it."""

    path: str
    blob: str
    node_id: str
    title: str
    deprecated: bool


def _read_version(path: str, blob: str, data: bytes) -> _Version:
    meta: Any = None
    name = path.rsplit("/", 1)[-1]
    if name.endswith(".md") and name not in RESERVED_FILENAMES:
        try:
            meta, _ = parse_frontmatter(data.decode("utf-8"))
        except (ValueError, yaml.YAMLError):
            pass  # half written, or not a concept: known by its path
    if not isinstance(meta, dict):
        meta = {}
    return _Version(
        path,
        blob,
        one_line(str(meta.get("x-kyo-id") or "")),
        one_line(str(meta.get("title") or "")) or path,
        str(meta.get("status")).strip().lower() == "deprecated",
    )


def _staged(repo: Path, bundle: Path) -> Tuple[List[_Version], List[_Version]]:
    """The staged files as they were, and as they are now."""
    raw = run(
        repo, bundle, "diff", "--cached", "--raw", "--no-renames", "--no-abbrev", "-z"
    )
    fields = raw.split(b"\0")[:-1]
    sides: Tuple[List[Tuple[str, str]], List[Tuple[str, str]]] = ([], [])
    for info, name in zip(fields[::2], fields[1::2], strict=True):
        path = name.decode("utf-8", "replace")
        for side, blob in zip(sides, info.decode("ascii").split()[2:4], strict=True):
            if blob.strip("0"):  # all zeros: no file on this side
                side.append((path, blob))
    wanted = "".join(f"{blob}\n" for side in sides for _, blob in side)
    out = run(repo, bundle, "cat-file", "--batch", stdin=wanted.encode("ascii"))
    at = 0
    read: Tuple[List[_Version], List[_Version]] = ([], [])
    for side, versions in zip(sides, read, strict=True):
        for path, blob in side:
            # "<blob> blob <size>\n<content>\n"
            end = out.index(b"\n", at)
            size = int(out[at:end].split()[2])
            data = out[end + 1 : end + 1 + size]
            at = end + 1 + size + 1
            versions.append(_read_version(path, blob, data))
    return read


def _describe(repo: Path, bundle: Path) -> str:
    """A commit message for staged changes Kyo didn't make here, worked out
    from the files. It says what changed, in the words Kyo's own writes use;
    who or which device did it can't be known."""
    old, new = _staged(repo, bundle)
    by_path = {v.path: v for v in old}
    pairs: List[Tuple[Optional[_Version], Optional[_Version]]] = []
    added = []
    for version in new:
        before = by_path.pop(version.path, None)
        if before:
            pairs.append((before, version))
        else:
            added.append(version)
    # A file gone from one path and new at another is a move if it is the
    # same concept, or without an id, the same content.
    for version in added:
        moved = next(
            (
                v
                for v in by_path.values()
                if (v.node_id or v.blob) == (version.node_id or version.blob)
            ),
            None,
        )
        if moved:
            del by_path[moved.path]
        pairs.append((moved, version))
    pairs += [(gone, None) for gone in by_path.values()]

    done: Dict[str, List[str]] = {}
    for before, after in pairs:
        version = after or before
        assert version is not None
        if before is None:
            action = "Create"
        elif after is None:
            action = "Delete"
        elif after.deprecated and not before.deprecated:
            action = "Retire"
        elif before.path != after.path:
            action = "Move"
        else:
            action = "Update"
        name = version.title + (f" ({version.node_id})" if version.node_id else "")
        if action == "Move" and before:
            name += f" from {before.path} to {version.path}"
        done.setdefault(action, []).append(f"{action} {name}")

    lines = [
        line
        for action in ("Create", "Update", "Retire", "Move", "Delete")
        for line in sorted(done.get(action, []))
    ]
    if len(lines) == 1:
        return f"{lines[0]}\n\n{_FOUND_NOTE}"
    counts = ", ".join(
        f"{len(done[action])} {word}"
        for action, word in (
            ("Create", "created"),
            ("Update", "updated"),
            ("Retire", "retired"),
            ("Move", "moved"),
            ("Delete", "deleted"),
        )
        if action in done
    )
    listed = [f"- {line}" for line in lines[:_MAX_LISTED]]
    if len(lines) > _MAX_LISTED:
        listed.append(f"- and {len(lines) - _MAX_LISTED} more")
    return "\n".join([f"{len(lines)} files: {counts}", "", _FOUND_NOTE, "", *listed])


def commit_changes(repo: Path, bundle: Path, message: Optional[str] = None) -> bool:
    """Commit whatever changed in the bundle; False if nothing did. Without
    a message the changes are ones Kyo found, not made, and are described
    from the files."""
    _run(repo, bundle, "add", "--all", ".")
    _untrack_links(repo, bundle)
    if not _run(repo, bundle, "diff", "--cached", "--name-only"):
        return False
    if message is None:
        try:
            message = _describe(repo, bundle)
        except Exception as e:  # a poor message must not cost the commit
            _log.warning("Kyo history: can't describe the changes: %s", e)
            message = FOUND_CHANGES
    _run(repo, bundle, "commit", "--quiet", "-m", message)
    return True


def init(repo: Path, bundle: Path) -> Dict[str, Any]:
    """Create the history and commit the bundle as it is. Safe to repeat."""
    if shutil.which("git") is None:
        raise HistoryError("git is not installed, or not on PATH")
    bundle.mkdir(parents=True, exist_ok=True)
    created = not repo.exists()
    if created:
        repo.mkdir(parents=True, mode=0o700)
        _run(repo, bundle, "init", "--quiet", "--initial-branch=main")
    # So that plain `git --git-dir=<repo> ...` works from any folder.
    _run(repo, bundle, "config", "core.bare", "false")
    _run(repo, bundle, "config", "core.worktree", str(bundle))
    _run(repo, bundle, "config", "core.fileMode", "false")
    # Hidden files are a sync tool's or an editor's, never concepts (§3.1), and
    # Resilio Sync names a file it is still receiving `note.md.!sync`.
    exclude = repo / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text(".*\n*.!sync\n", encoding="utf-8")
    # Record files byte for byte, whatever a .gitattributes in the bundle says.
    (repo / "info" / "attributes").write_text(
        "* -text -filter -ident -working-tree-encoding\n", encoding="utf-8"
    )
    message = "Start of history" if created else None
    committed = commit_changes(repo, bundle, message)
    return {"repository": str(repo), "created": created, "committed": committed}


def commit(repo: Path, bundle: Path, message: Optional[str] = None) -> bool:
    """commit_changes, for after a write that is already saved. False if there is no history,
    nothing changed, or git failed (logged)."""
    if not repo.is_dir():
        return False
    try:
        return commit_changes(repo, bundle, message)
    except HistoryError as e:
        what = message or FOUND_CHANGES
        _log.warning("Kyo history: %r was saved but not committed: %s", what, e)
        return False


def log(repo: Path, bundle: Path, limit: int = 20) -> List[Dict[str, Any]]:
    """The latest commits, newest first, with the files each one touched."""
    if not repo.is_dir():
        raise HistoryError("there is no history yet; run `kyo-cli history init`")
    out: List[Dict[str, Any]] = []
    text = _run(
        repo,
        bundle,
        "log",
        f"--max-count={max(limit, 1)}",
        "--name-only",
        "--format=%x1e%h%x1f%cI%x1f%s",
    )
    for entry in text.split("\x1e")[1:]:
        head, _, files = entry.partition("\n")
        commit_id, at, message = head.split("\x1f", 2)
        out.append(
            {
                "commit": commit_id,
                "at": at,
                "message": message,
                "files": files.split("\n")[1:-1] if files.strip() else [],
            }
        )
    return out


__all__ = [
    "DEVICE_FILE",
    "FOUND_CHANGES",
    "HistoryError",
    "REPOSITORY",
    "commit",
    "commit_changes",
    "git",
    "init",
    "log",
    "run",
]
