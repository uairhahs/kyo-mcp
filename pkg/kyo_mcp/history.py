"""An optional git history of the bundle: one commit for each write.

The repository sits beside the database (`history.git`), and the bundle is
only its working tree. Nothing is added to the bundle, because the bundle
is often a synced folder: two devices writing one synced `.git` corrupt it,
and a sync that rolls the bundle back would roll its history back too. So
each device keeps its own repository. Devices exchange commits through a
git remote (sync.py); without one, another device's writes that arrive some
other way appear as edits made outside Kyo.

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
from typing import Any, Dict, List, Optional

REPOSITORY = "history.git"
OUTSIDE_EDITS = "Edits made outside Kyo"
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


def commit_changes(repo: Path, bundle: Path, message: str) -> bool:
    """Commit whatever changed in the bundle; False if nothing did."""
    _run(repo, bundle, "add", "--all", ".")
    _untrack_links(repo, bundle)
    if not _run(repo, bundle, "diff", "--cached", "--name-only"):
        return False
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
    # Hidden files are a sync tool's or an editor's, never concepts (§3.1), and
    # Resilio Sync names a file it is still receiving `note.md.!sync`.
    exclude = repo / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text(".*\n*.!sync\n", encoding="utf-8")
    # Record files byte for byte, whatever a .gitattributes in the bundle says.
    (repo / "info" / "attributes").write_text(
        "* -text -filter -ident -working-tree-encoding\n", encoding="utf-8"
    )
    message = "Start of history" if created else OUTSIDE_EDITS
    committed = commit_changes(repo, bundle, message)
    return {"repository": str(repo), "created": created, "committed": committed}


def commit(repo: Path, bundle: Path, message: str) -> bool:
    """Commit whatever changed in the bundle. False if there is no history,
    nothing changed, or git failed (logged)."""
    if not repo.is_dir():
        return False
    try:
        return commit_changes(repo, bundle, message)
    except HistoryError as e:
        _log.warning("Kyo history: %r was saved but not committed: %s", message, e)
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
    "HistoryError",
    "OUTSIDE_EDITS",
    "REPOSITORY",
    "commit",
    "commit_changes",
    "git",
    "init",
    "log",
    "run",
]
