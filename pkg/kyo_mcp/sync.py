"""Sync the bundle between devices through a git remote the user owns.

The remote is any private git repository. Kyo runs no server and stores no
credentials: git's own (an SSH key, a credential helper) are used.

A sync takes these steps, and repeats them if the remote or the bundle
changed meanwhile:

1. Fetch the remote.
2. Commit what is new here.
3. Merge the two, concept by concept (merge.py), without touching the bundle.
4. Write the result to the bundle and move the history to it, under the
   store's lock. Files are written before the history moves, so if Kyo is
   stopped halfway, the next sync finds the rest still to do.
5. Push. Never by force.

Only step 4 holds up other writes, and only while files are written. An
unreachable remote is ordinary: the next sync tries again (SyncError).
Anything that could spread damage waits for the user (SyncBlocked): most of
the catalogue disappearing, a secret about to be pushed, a rewritten remote.

Whoever can write to the remote can put text before the user's agents and
claim reviews, so access to it is full trust.
"""

import datetime
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from kyo_mcp import history, store
from kyo_mcp.common import now_iso, parse_instant
from kyo_mcp.history import HistoryError
from kyo_mcp.merge import Files, MergeResult, concept_ids, merge_bundles
from kyo_mcp.okf_schema import OKFConcept

# Not "origin": the user may have added a remote of their own.
REMOTE = "kyo-sync"
BRANCH = "refs/heads/main"
TRACKING = f"refs/remotes/{REMOTE}/main"
INTERVAL = 300.0  # seconds between looks at the remote
SETTLE = 5.0  # seconds to wait after a write, for the ones that follow
POLL = 3.0  # seconds between looks at the bundle's files (watch)
NETWORK_TIMEOUT = 120
_ATTEMPTS = 5

_log = logging.getLogger(__name__)
_DEVICE = re.compile(r"[\w][\w .-]{0,39}")

# Only forms that are hardly ever anything else: a false alarm stops the sync.
_SECRETS = {
    "a private key": re.compile(
        rb"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----\s+[\w+/=]{16}"
    ),
    "an AWS access key": re.compile(rb"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "a GitHub token": re.compile(
        rb"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{60,})"
    ),
    "a GitLab token": re.compile(rb"\bglpat-[\w-]{20,}"),
    "a Slack token": re.compile(rb"\bxox[abeoprs]-[\w-]{20,}"),
    "an Anthropic key": re.compile(rb"\bsk-ant-[\w-]{24,}"),
    "an OpenAI key": re.compile(rb"\bsk-(?:proj-|svcacct-)[\w-]{24,}"),
    "a Google API key": re.compile(rb"\bAIza[\w-]{35}\b"),
    "a PyPI token": re.compile(rb"\bpypi-AgE[\w-]{40,}"),
    "an npm token": re.compile(rb"\bnpm_[A-Za-z0-9]{36}\b"),
}


class SyncError(RuntimeError):
    """This sync didn't work, and a later one may."""


class SyncBlocked(SyncError):
    """Syncing waits for the user to decide something."""


# --- State ---------------------------------------------------------------------


def _data_dir(db_path: Optional[Path]) -> Path:
    return store.history_repository(db_path).parent


def _load_state(db_path: Optional[Path]) -> Dict[str, Any]:
    try:
        state = json.loads((_data_dir(db_path) / "sync.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_state(db_path: Optional[Path], **changes: Any) -> None:
    state = {**_load_state(db_path), **changes}
    text = json.dumps({k: v for k, v in state.items() if v is not None}, indent=2)
    store.write_file(_data_dir(db_path) / "sync.json", text)


def configured(db_path: Optional[Path] = None) -> bool:
    """Whether this device syncs. Cheap: called on every CLI command."""
    return (store.history_repository(db_path) / history.DEVICE_FILE).is_file()


def _refusal_file(db_path: Optional[Path]) -> Path:
    return _data_dir(db_path) / "sync-refused"


def refusal(db_path: Optional[Path] = None) -> Optional[str]:
    """Why sync must not be set up on this device, or None if it may be. A
    file that can't be read still refuses."""
    file = _refusal_file(db_path)
    if not file.exists():
        return None
    try:
        reason = file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        reason = ""
    return reason or "no reason was given"


def refuse(reason: str, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Make `setup` and `join` fail on this device, for one whose notes
    another tool already syncs."""
    if configured(db_path):
        raise SyncError("this device syncs; run `kyo-cli sync stop` first")
    reason = " ".join(reason.split())
    if not reason:
        raise SyncError("give a reason: it is what someone who tries setup will see")
    store.write_file(_refusal_file(db_path), f"{reason}\n")
    return {"refused": True, "reason": reason}


def allow(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Undo `refuse`."""
    was = refusal(db_path) is not None
    _refusal_file(db_path).unlink(missing_ok=True)
    return {"refused": False, "was_refused": was}


def _check_allowed(db_path: Optional[Path]) -> None:
    reason = refusal(db_path)
    if reason is not None:
        raise SyncError(
            f"sync is refused on this device: {reason}. Only the user should "
            "change that, with `kyo-cli sync allow`."
        )


# --- Git -----------------------------------------------------------------------


class _Repo:
    def __init__(self, db_path: Optional[Path], interactive: bool) -> None:
        self.db_path = db_path
        self.path = store.history_repository(db_path)
        self.bundle = store.bundle_dir(db_path)
        self.interactive = interactive

    def run(self, *args: str, **options: Any) -> bytes:
        return history.run(self.path, self.bundle, *args, **options)

    def text(self, *args: str) -> str:
        return self.run(*args).decode("utf-8", "replace").strip()

    def ok(self, *args: str) -> bool:
        return history.git(self.path, self.bundle, *args).returncode == 0

    def commit_id(self, name: str) -> Optional[str]:
        done = history.git(
            self.path,
            self.bundle,
            "rev-parse",
            "--verify",
            "--quiet",
            f"{name}^{{commit}}",
        )
        return done.stdout.decode().strip() or None

    def is_ancestor(self, older: str, newer: str) -> bool:
        return self.ok("merge-base", "--is-ancestor", older, newer)

    def network(self, *args: str) -> Tuple[int, str, str]:
        """Run git against the remote with the user's own credentials, and
        never wait for a prompt nobody can see."""
        env = {
            k: os.environ[k]
            for k in ("GIT_SSH_COMMAND", "GIT_SSH", "GIT_ASKPASS")
            if k in os.environ
        }
        if not self.interactive:
            env["GIT_TERMINAL_PROMPT"] = "0"
            env["GCM_INTERACTIVE"] = "never"
            if "GIT_SSH_COMMAND" not in env and "GIT_SSH" not in env:
                if not self.ok("config", "--get", "core.sshCommand"):
                    env["GIT_SSH_COMMAND"] = "ssh -oBatchMode=yes -oConnectTimeout=15"
        try:
            done = history.git(
                self.path, self.bundle, *args, env=env, timeout=NETWORK_TIMEOUT
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise SyncError(f"git {args[0]}: {type(e).__name__}") from e
        return (
            done.returncode,
            done.stdout.decode("utf-8", "replace"),
            done.stderr.decode("utf-8", "replace").strip(),
        )

    def files(self, commit: Optional[str], *, markdown_only: bool = False) -> Files:
        """A commit's files. Links, submodules and hidden files aren't part
        of a bundle, so they are passed over, and never written here."""
        if commit is None:
            return {}
        found: List[Tuple[str, bytes]] = []
        for entry in self.run("ls-tree", "-r", "-z", commit).split(b"\0"):
            if not entry:
                continue
            head, _, raw = entry.partition(b"\t")
            mode, _, blob = head.split(b" ")
            try:
                name = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if markdown_only and not name.endswith(".md"):
                continue
            parts = name.split("/")
            if mode.startswith(b"100") and not any(p.startswith(".") for p in parts):
                found.append((name, blob))
        contents = self.objects(blob for _, blob in found)
        return {name: contents[blob] for name, blob in found}

    def objects(self, ids: Iterable[bytes]) -> Dict[bytes, bytes]:
        """The contents of blobs and commits, by id."""
        wanted = list(dict.fromkeys(ids))
        data = self.run(
            "cat-file", "--batch", stdin=b"".join(i + b"\n" for i in wanted)
        )
        out: Dict[bytes, bytes] = {}
        at = 0
        for object_id in wanted:
            end = data.index(b"\n", at)
            fields = data[at:end].split(b" ")
            if len(fields) != 3:
                raise SyncError(f"the history is missing {object_id.decode()}")
            size = int(fields[2])
            out[object_id] = data[end + 1 : end + 1 + size]
            at = end + 1 + size + 1
        return out

    def write_commit(self, files: Files, message: str, parents: List[str]) -> str:
        """A commit of `files`, made without the bundle or the index."""
        with tempfile.TemporaryDirectory(dir=self.path) as tmp:
            names = sorted(files)
            for n, name in enumerate(names):
                Path(tmp, str(n)).write_bytes(files[name])
            listing = "".join(f"{Path(tmp, str(n))}\n" for n in range(len(names)))
            blobs = self.run(
                "hash-object",
                "-w",
                "--no-filters",
                "--stdin-paths",
                stdin=listing.encode(),
            )
            entries = "".join(
                f"100644 {blob}\t{name}\0"
                for blob, name in zip(blobs.decode().split(), names, strict=True)
            )
            env = {"GIT_INDEX_FILE": str(Path(tmp, "index"))}
            self.run("read-tree", "--empty", env=env)
            self.run(
                "update-index", "-z", "--index-info", stdin=entries.encode(), env=env
            )
            tree = self.run("write-tree", env=env).decode().strip()
        parent_args = [arg for parent in parents for arg in ("-p", parent)]
        return self.text("commit-tree", tree, *parent_args, "-m", message)


# --- One sync --------------------------------------------------------------------


def _fetch(repo: _Repo) -> Optional[str]:
    """The remote's latest commit, or None if it has none yet."""
    known = repo.commit_id(TRACKING)
    code, _, error = repo.network(
        "-c",
        "fetch.fsckObjects=true",
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-recurse-submodules",
        REMOTE,
        f"+{BRANCH}:{TRACKING}",
    )
    if code:
        if "couldn't find remote ref" not in error:
            raise SyncError(f"can't reach the remote: {error}")
        if known is None:
            return None
        raise SyncBlocked(
            "the remote used to have the catalogue and is empty now. If that is "
            "deliberate, run `kyo-cli sync stop` and `kyo-cli sync setup` again."
        )
    latest = repo.commit_id(TRACKING)
    if known and latest and not repo.is_ancestor(known, latest):
        repo.run("update-ref", TRACKING, known)
        raise SyncBlocked(
            "the remote's history was rewritten, so merging could bring back what "
            "was removed from it. To take it as it is now, run `kyo-cli sync stop` "
            "and `kyo-cli sync join` again."
        )
    return latest


def _commit_local(repo: _Repo) -> Optional[str]:
    """Commit what changed here, and return the history's latest commit."""
    try:
        store.refresh(repo.db_path)
    except (store.MassRemovalError, store.InterruptedMove) as e:
        raise SyncBlocked(str(e)) from e
    history.commit_changes(repo.path, repo.bundle)
    return repo.commit_id("HEAD")


def _check_removals(before: Files, after: Files, where: str) -> None:
    """Most concepts disappearing at once is more often a fault than a
    decision (store._check_removals), and a sync would spread it."""
    had = concept_ids(before)
    gone = len(had - concept_ids(after))
    if gone >= 2 and gone * 2 > len(had):
        raise SyncBlocked(
            f"this sync would remove {gone} of {len(had)} concepts {where}, so "
            "nothing was changed. If they were deleted on purpose, run "
            "`kyo-cli sync now --allow-mass-removal`."
        )


def _apply(
    repo: _Repo, head: Optional[str], old: Files, new: Files, commit: str
) -> bool:
    """Make the bundle and the history match `commit`. False, with nothing
    changed, if the bundle changed since `head`."""
    with store.locked(repo.db_path):
        if _commit_local(repo) != head:
            return False
        root = repo.bundle
        real_root = root.resolve()
        write = {name: data for name, data in new.items() if old.get(name) != data}
        remove = [name for name in old if name not in new]
        for name in write:
            file = root / name
            if (
                ".." in name.split("/")
                or file.is_symlink()
                or not file.parent.resolve().is_relative_to(real_root)
            ):
                raise SyncBlocked(
                    f"{name} would be written through a link, or outside the bundle. "
                    "Remove the link and sync again."
                )
            if (
                name not in old
                and file.is_file()
                and name.casefold() not in {n.casefold() for n in remove}
            ):
                raise SyncBlocked(
                    f"{name} exists here but isn't in the history. Move it away "
                    "and sync again."
                )

        # On a case-insensitive disk `A.md` and `a.md` are one file, and a
        # file and a folder never share a name, so the old one goes first.
        # Otherwise removing comes last: stopped halfway, nothing is missing.
        incoming = {name.casefold() for name in write}
        folders = {
            "/".join(parts[:n])
            for parts in (name.split("/") for name in incoming)
            for n in range(1, len(parts))
        }

        def in_the_way(name: str) -> bool:
            low = name.casefold()
            above = low.split("/")
            return low in incoming | folders or any(
                "/".join(above[:n]) in incoming for n in range(1, len(above))
            )

        first = [name for name in remove if in_the_way(name)]
        for name in first:
            store.remove_file(root / name, root)
        for name, data in sorted(write.items()):
            store.write_file(root / name, data)
        for name in remove:
            if name not in first:
                store.remove_file(root / name, root)
        repo.run("update-ref", "HEAD", commit, *([head] if head else []))
        repo.run("read-tree", commit)
        store.refresh(repo.db_path, allow_mass_removal=True)
        return True


def _last_shared(repo: _Repo, head: str, remote: str, mine: Files) -> Files:
    """What to merge from when two histories share no commit, as when another
    sync tool copied the notes: for each file here, its latest version that
    the remote's history has too. An old copy is then known from a new note,
    and doesn't bring back what was deleted since."""
    theirs = {
        line.split(b" ", 1)[0]
        for line in repo.run("rev-list", "--objects", remote).splitlines()
    }
    shared: Dict[str, bytes] = {}
    for line in repo.run("rev-list", "--objects", head).splitlines():  # newest first
        object_id, _, raw = line.partition(b" ")
        name = raw.decode("utf-8", "replace")
        if object_id in theirs and name in mine:
            shared.setdefault(name, object_id)
    contents = repo.objects(shared.values())
    return {name: contents[object_id] for name, object_id in shared.items()}


def _find_secret(data: bytes) -> Optional[str]:
    return next((kind for kind, rx in _SECRETS.items() if rx.search(data)), None)


def _without_secrets(
    repo: _Repo, head: str, remote: Optional[str], files: Files
) -> str:
    """`head`, or a commit to push in its place. Refuses to push a secret
    that is in a note now. One that was removed again is still in the
    commits, so they become one commit without it; the originals are kept
    on this device."""
    listed = repo.run(
        "rev-list", "--objects", head, *([f"^{remote}"] if remote else [])
    ).splitlines()
    objects = repo.objects(line.split(b" ", 1)[0] for line in listed)
    bad = {i for i, data in objects.items() if _find_secret(data)}
    if not bad:
        return head
    found = []
    published = set((repo.files(remote) if remote else {}).values())
    for name, data in sorted(files.items()):
        kind = _find_secret(data)
        if kind and data not in published:
            found.append(f"{name} (looks like {kind})")
    if found:
        raise SyncBlocked(
            f"not pushed, because a secret can't be taken back: {', '.join(found)}. "
            "Take it out of the note and sync again, or, if it isn't one, run "
            "`kyo-cli sync now --allow-secrets`."
        )
    with store.locked(repo.db_path):
        if repo.commit_id("HEAD") != head:
            raise _Moved
        clean = repo.write_commit(
            files, "Changes up to now, as one commit", [remote] if remote else []
        )
        repo.run("update-ref", f"refs/kyo/kept/{head[:12]}", head)
        repo.run("update-ref", "HEAD", clean, head)
        repo.run("read-tree", clean)
    return clean


class _Moved(Exception):
    """The bundle or the remote changed during a sync: start over.
    `applied` says whether the merge was already written to the bundle."""

    def __init__(self, applied: bool = False) -> None:
        super().__init__()
        self.applied = applied


def _future_dates(files: Files) -> List[str]:
    """Concepts dated later than now. They would win every conflict."""
    limit = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
    out = []
    for name, data in sorted(files.items()):
        if not name.endswith(".md"):
            continue
        try:
            concept, _ = OKFConcept.from_markdown(data.decode("utf-8"))
        except Exception:  # noqa: BLE001 - not a concept, or not readable
            continue
        at = parse_instant(concept.generated.at if concept.generated else None)
        if at and at > limit:
            out.append(name)
    return out


def _result(
    pushed: bool, before: Files, after: Files, merged: MergeResult
) -> Dict[str, Any]:
    return {
        "pushed": pushed,
        "received": len([n for n in after if before.get(n) != after[n]]),
        "removed": len([n for n in before if n not in after]),
        "conflicts": merged.conflicted,
        "restored": merged.restored,
        "renamed": merged.renamed,
    }


def _plan(
    repo: _Repo, head: Optional[str], remote: Optional[str], join: bool
) -> Tuple[Files, Files, MergeResult]:
    if head is None and remote is None:
        raise SyncBlocked("there is nothing to sync yet: the catalogue is empty")
    if head == remote:  # the usual case, so it reads no notes
        return {}, {}, MergeResult({}, [], [], {})
    mine, theirs = repo.files(head), repo.files(remote)
    base: Files = {}
    if head and remote:
        found = history.git(repo.path, repo.bundle, "merge-base", head, remote)
        shared = found.stdout.decode().split()
        if shared:
            base = repo.files(shared[0])
        elif not join:
            raise SyncBlocked(
                "the remote holds a catalogue with a separate history. To combine "
                "the two, run `kyo-cli sync stop` and `kyo-cli sync join`."
            )
        else:
            base = _last_shared(repo, head, remote, mine)
    if head is None:
        base, merged = {}, merge_bundles(theirs, theirs, theirs)
    elif remote is None:
        merged = merge_bundles(mine, mine, mine)  # only tidies names and ids
    elif mine == theirs:
        merged = MergeResult(mine, [], [], {})
    else:
        merged = merge_bundles(base, mine, theirs)
    return mine, theirs, merged


def _preview_key(repo: _Repo, head: Optional[str], remote: Optional[str]) -> str:
    tree = repo.text("rev-parse", f"{head}^{{tree}}") if head else "empty"
    return f"{tree}:{remote or 'empty'}"


def _changes(before: Files, after: Files) -> Dict[str, Any]:
    from kyo_mcp.merge import _read

    old, new = _read(before).notes, _read(after).notes
    both = sorted(old.keys() & new.keys())
    return {
        "added": sorted(new.keys() - old.keys()),
        "removed": sorted(old.keys() - new.keys()),
        "moved": {
            i: [old[i].path, new[i].path] for i in both if old[i].path != new[i].path
        },
        "edited": [i for i in both if old[i].state() != new[i].state()],
    }


# Settings that decide how git reaches a remote. Not `remote.*`: the preview
# adds its own.
_CONNECTION = re.compile(
    r"(core\.(sshcommand|askpass|gitproxy)|(credential|http|url|ssh)\..+)"
)


def _copy_connection(live: _Repo, repo: _Repo) -> None:
    """Give `repo` the connection settings of the live history's own config.
    Written to the file: an argument could show a token in the process list."""

    def quoted(text: str) -> str:
        return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

    lines: List[str] = []
    listed = live.run("config", "--local", "--includes", "--list", "-z")
    for item in listed.decode("utf-8", "surrogateescape").split("\0"):
        key, given, value = item.partition("\n")
        if not _CONNECTION.fullmatch(key):
            continue
        section, _, rest = key.partition(".")
        subsection, _, name = rest.rpartition(".")
        lines.append(
            f'[{section} "{quoted(subsection)}"]' if subsection else f"[{section}]"
        )
        lines.append(f'\t{name} = "{quoted(value)}"' if given else f"\t{name}")
    if lines:
        with (repo.path / "config").open("ab") as config:
            text = "\n".join(["", *lines, ""])
            config.write(text.encode("utf-8", "surrogateescape"))


def preview(
    db_path: Optional[Path] = None, *, url: Optional[str] = None
) -> Dict[str, Any]:
    """Run the real merge against a temporary history and never apply or push."""
    join = url is not None
    live = _Repo(db_path, interactive=True)
    if join == configured(db_path):
        raise SyncError(
            "Use sync now --preview on a configured device or sync join URL --preview on a new one."
        )
    if url is not None:
        url = _checked_url(url, live.bundle)
        if _is_public(url):
            raise SyncError("Choose a private remote.")
    else:
        url = live.text("remote", "get-url", REMOTE)
    with tempfile.TemporaryDirectory() as tmp:
        repo = _Repo(Path(tmp) / "preview.db", interactive=True)
        with store.locked(db_path):
            store._check_bundle_root(live.bundle, db_path)
            if store.move_journal(db_path).exists():
                raise SyncBlocked(
                    "Complete the pending move with kyo-cli refresh first."
                )
            if live.bundle.is_dir():
                repo.bundle = live.bundle
            elif not join or live.path.exists():
                raise SyncBlocked("Restore the missing bundle before previewing.")
            if live.path.is_dir():
                # Keep the same ancestry without copying the notes' entire history.
                repo.path.mkdir()
                repo.run("init", "--quiet", "--initial-branch=main")
                # Bytes: git doesn't accept the "\r\n" text mode writes on Windows.
                (repo.path / "objects/info/alternates").write_bytes(
                    f"{(live.path / 'objects').as_posix()}\n".encode()
                )
                for ref in ("HEAD", TRACKING):
                    commit = live.commit_id(ref)
                    if commit:
                        repo.run("update-ref", ref, commit)
                if repo.commit_id("HEAD"):
                    repo.run("read-tree", "HEAD")
            history.init(repo.path, repo.bundle)
            if live.path.is_dir():
                _copy_connection(live, repo)
            head = repo.commit_id("HEAD")
        repo.run("remote", "add", REMOTE, url)
        remote = _fetch(repo)
        if join and not concept_ids(repo.files(remote)):
            raise SyncError("The remote has no concepts to join.")
        mine, theirs, merged = _plan(repo, head, remote, join)
        return {
            "preview": _preview_key(repo, head, remote),
            "local": _changes(mine, merged.files),
            "remote": _changes(theirs, merged.files),
            "restored": merged.restored,
            "conflicts": merged.conflicted,
            "renamed": merged.renamed,
        }


def _attempt(
    repo: _Repo,
    join: bool,
    allow_mass_removal: bool,
    allow_secrets: bool,
    expected: Optional[str] = None,
) -> Dict[str, Any]:
    remote = _fetch(repo)
    with store.locked(repo.db_path):
        head = _commit_local(repo)
    if expected is not None and expected != _preview_key(repo, head, remote):
        raise SyncBlocked(
            "The local notes or remote changed. Preview again before syncing."
        )
    mine, theirs, merged = _plan(repo, head, remote, join)
    if head == remote:
        return _result(False, {}, {}, merged)
    files = merged.files
    if not allow_mass_removal:
        _check_removals(mine, files, "here")
        _check_removals(theirs, files, "from the remote")

    if head and files == mine and (remote is None or repo.is_ancestor(remote, head)):
        target = head
    elif (
        remote and files == theirs and (head is None or repo.is_ancestor(head, remote))
    ):
        target = remote
    else:
        behind = remote and (head is None or not repo.is_ancestor(remote, head))
        parents = [c for c in (head, remote if behind else None) if c]
        message = "Merge another device's changes" if behind else "Tidy names and ids"
        target = repo.write_commit(files, message, parents)
    if target != head and not _apply(repo, head, mine, files, target):
        raise _Moved

    pushed = False
    if target != remote:
        outgoing = target
        if not allow_secrets:
            outgoing = _without_secrets(repo, target, remote, files)
        code, _, error = repo.network(
            "push", "--quiet", "--no-follow-tags", REMOTE, f"{outgoing}:{BRANCH}"
        )
        if code:
            if re.search(
                r"rejected|fetch first|non-fast-forward|cannot lock ref", error
            ):
                if not re.search(r"hook declined|protected|denied", error):
                    raise _Moved(applied=target != head)
            raise SyncError(f"can't push: {error}")
        repo.run("update-ref", TRACKING, outgoing)
        pushed = True

    result = _result(pushed, mine, files, merged)
    late = _future_dates(files)
    result["warnings"] = late and [
        "these notes are dated in the future, so they win every conflict; check "
        f"the clock of the device that wrote them: {', '.join(late[:10])}"
    ]
    return result


def sync_now(
    db_path: Optional[Path] = None,
    interactive: bool = False,
    allow_mass_removal: bool = False,
    allow_secrets: bool = False,
    wait: float = 60,
    _join: bool = False,
    expected: Optional[str] = None,
) -> Dict[str, Any]:
    """Bring this device and the remote in line. Raises SyncError, or
    SyncBlocked when the user has to decide something."""
    if not configured(db_path):
        raise SyncError("sync is not set up; see `kyo-cli sync setup` and `sync join`")
    repo = _Repo(db_path, interactive)
    with store.only_one(_data_dir(db_path) / "sync.lock", wait) as mine:
        if not mine:
            raise SyncError("another Kyo process is syncing")
        _save_state(db_path, tried=now_iso())
        try:
            for attempt in range(_ATTEMPTS):
                try:
                    result = _attempt(
                        repo, _join, allow_mass_removal, allow_secrets, expected
                    )
                    break
                except _Moved as moved:
                    if moved.applied:
                        # The previewed merge is in the bundle, so its token
                        # can't match again. Finish as an ordinary sync.
                        expected = None
                    time.sleep(0.2 * attempt)
            else:
                raise SyncError(
                    "the catalogue kept changing; the next sync tries again"
                )
        except (HistoryError, OSError) as e:
            _save_state(db_path, error=str(e), blocked=None)
            raise SyncError(str(e)) from e
        except SyncError as e:
            blocked = isinstance(e, SyncBlocked) or None
            _save_state(db_path, error=str(e), blocked=blocked)
            raise
        # Kept, as a sync in the background has nobody to tell. One that had
        # nothing to do looked at no notes, and leaves them as they were.
        if "warnings" in result:
            _save_state(db_path, warnings=result["warnings"] or None)
        _save_state(db_path, synced=now_iso(), error=None, blocked=None)
        return result


# --- Setting it up -------------------------------------------------------------


def _checked_url(url: str, bundle: Path) -> str:
    url = url.strip()
    if not url or url.startswith("-") or "::" in url.split("/", 1)[0]:
        raise SyncError(f"{url!r} is not a git remote")
    if "://" in url:
        parts = urlsplit(url)
        if parts.scheme not in ("https", "http", "ssh", "git", "file"):
            raise SyncError(f"{parts.scheme}:// is not supported")
        if parts.password or (parts.username and parts.scheme in ("http", "https")):
            raise SyncError(
                "leave the user name and password out of the URL: it is stored as "
                "plain text. Git asks for them, and its credential helper keeps them."
            )
        return url
    if re.match(r"^[^/\\]{2,}:", url):  # host:path, but not C:\path
        return url
    path = Path(url).expanduser().resolve()
    if path.is_relative_to(bundle.resolve()):
        raise SyncError("the remote can't be inside the catalogue's own folder")
    return str(path)


def _is_public(url: str) -> bool:
    """Whether anyone can read the remote: ask for it with no credentials.
    An SSH address is tried over HTTPS, where a forge serves public ones."""
    if "://" in url:
        parts = urlsplit(url)
        if parts.scheme == "file":
            return False
        if parts.scheme == "ssh":
            url = f"https://{parts.hostname}{parts.path}"
    elif match := re.match(r"^(?:[^@/\\]+@)?([^:/\\]{2,}):(.*)$", url):
        url = f"https://{match[1]}/{match[2].lstrip('/')}"
    else:
        return False
    with tempfile.TemporaryDirectory() as home:  # no .netrc, no git config
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.pop("SSH_ASKPASS", None)
        env.update(
            HOME=home,
            USERPROFILE=home,
            XDG_CONFIG_HOME=home,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=str(Path(home, "none")),
            GIT_TERMINAL_PROMPT="0",
            GCM_INTERACTIVE="never",
        )
        try:
            done = subprocess.run(
                ["git", "ls-remote", "--", url],
                cwd=home,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            return False
    return done.returncode == 0


def _connect(
    url: str,
    device: str,
    db_path: Optional[Path],
    join: bool,
    expected: Optional[str] = None,
) -> Dict[str, Any]:
    _check_allowed(db_path)
    if configured(db_path):
        raise SyncError("this device already syncs; `kyo-cli sync stop` disconnects it")
    if not _DEVICE.fullmatch(device):
        raise SyncError(
            "the device label can have letters, digits, spaces, dots, dashes and "
            "underscores, up to 40. It is in every commit the remote's host stores."
        )
    if shutil.which("git") is None:
        raise SyncError("git is not installed, or not on PATH")
    repo = _Repo(db_path, interactive=True)
    url = _checked_url(url, repo.bundle)
    if _is_public(url):
        raise SyncError(
            f"anyone can read {url}. Make it private first: the catalogue would be "
            "public."
        )
    with store.locked(db_path):
        store.refresh(db_path)
        history.init(repo.path, repo.bundle)
    code, listed, error = repo.network("ls-remote", "--heads", "--", url)
    if code:
        raise SyncError(f"can't read {url}: {error}")
    heads = {line.split("\t")[1] for line in listed.splitlines() if "\t" in line}
    taken = SyncError(
        f"{url} already has something in it. If it is your catalogue, from "
        "another device, use `kyo-cli sync join`; otherwise make an empty one."
    )
    if heads and not join and BRANCH not in heads:
        raise taken
    if join and BRANCH not in heads:
        raise SyncError(
            f"{url} has no catalogue yet. Run `kyo-cli sync setup` on the device "
            "that has it."
        )
    repo.ok("remote", "remove", REMOTE)  # left by a setup that was interrupted
    repo.run("remote", "add", REMOTE, url)
    try:
        if join:
            latest = _fetch(repo)
            if not concept_ids(repo.files(latest)):
                raise SyncError(f"{url} is not a Kyo catalogue: it holds no concepts")
        elif heads:  # fine if it is this history, pushed there by hand before
            _fetch(repo)
            if not repo.ok("merge-base", "HEAD", TRACKING):
                raise taken
        (repo.path / history.DEVICE_FILE).write_text(f"{device}\n", encoding="utf-8")
        result = sync_now(db_path, interactive=True, _join=join, expected=expected)
    except BaseException:
        stop(db_path)
        raise
    return {"remote": url, "device": device, **result}


def own_remotes(db_path: Optional[Path] = None) -> Dict[str, str]:
    """The remotes the user has added to the history, by name."""
    repo = _Repo(db_path, interactive=False)
    if not repo.path.is_dir():
        return {}
    names = [n for n in repo.text("remote").splitlines() if n != REMOTE]
    return {n: repo.text("config", "--get", f"remote.{n}.url") for n in names}


def setup(
    url: Optional[str], device: str, db_path: Optional[Path] = None
) -> Dict[str, Any]:
    """Start syncing: put this device's catalogue in an empty remote. With no
    URL, use the one remote the user already added to the history."""
    _check_allowed(db_path)
    if not url:
        remotes = own_remotes(db_path)
        if len(remotes) != 1:
            raise SyncError(
                "which remote? Give its URL"
                + (f"; the history has {', '.join(remotes)}" if remotes else "")
            )
        url = next(iter(remotes.values()))
    return _connect(url, device, db_path, join=False)


def offer(db_path: Optional[Path] = None) -> str:
    """How to have the history pushed, for someone who has only started one."""
    if configured(db_path) or refusal(db_path) is not None:
        return ""
    remotes = own_remotes(db_path)
    if len(remotes) == 1:
        name, url = next(iter(remotes.items()))
        return (
            f"To push each change to {name} ({url}) from now on: "
            "kyo-cli sync setup --device LABEL"
        )
    return (
        "This history is only on this device. To push each change to a private "
        "git remote of yours: kyo-cli sync setup URL --device LABEL"
    )


def join(
    url: str,
    device: str,
    db_path: Optional[Path] = None,
    *,
    expected: Optional[str] = None,
) -> Dict[str, Any]:
    """Sync this device with a catalogue another device put in the remote.
    Concepts already here are merged into it."""
    return _connect(url, device, db_path, join=True, expected=expected)


def stop(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Disconnect this device. The catalogue, its history and the remote
    stay as they are."""
    repo = _Repo(db_path, interactive=False)
    was = configured(db_path)
    if repo.path.is_dir():
        (repo.path / history.DEVICE_FILE).unlink(missing_ok=True)
        repo.ok("remote", "remove", REMOTE)
        repo.ok("update-ref", "-d", TRACKING)
    (_data_dir(db_path) / "sync.json").unlink(missing_ok=True)
    return {"stopped": was}


def status(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """How syncing is going, without contacting the remote."""
    if not configured(db_path):
        reason = refusal(db_path)
        return {"configured": False, **({"refused": reason} if reason else {})}
    repo = _Repo(db_path, interactive=False)
    remote = repo.commit_id(TRACKING)
    since = f"{TRACKING}..HEAD" if remote else "HEAD"
    state = _load_state(db_path)
    return {
        "configured": True,
        "remote": repo.text("config", "--get", f"remote.{REMOTE}.url"),
        "device": (repo.path / history.DEVICE_FILE).read_text("utf-8").strip(),
        "last_synced": state.get("synced"),
        "waiting_to_push": int(repo.text("rev-list", "--count", since)),
        "error": state.get("error"),
        "needs_you": bool(state.get("blocked")),
        **({"warnings": state["warnings"]} if state.get("warnings") else {}),
    }


def problem(db_path: Optional[Path] = None) -> str:
    """One line if syncing needs the user, has failed for days, or found
    something to warn about, else ""."""
    if not configured(db_path):
        return ""
    state = _load_state(db_path)
    if state.get("blocked"):
        return f"Kyo sync is waiting for the user: {state.get('error')}"
    synced = parse_instant(state.get("synced"))
    if state.get("error") and synced:
        days = (datetime.datetime.now(datetime.timezone.utc) - synced).days
        if days >= 2:
            return f"Kyo has not synced for {days} days: {state['error']}"
    if state.get("warnings"):
        return f"Kyo sync warning, for the user: {'; '.join(state['warnings'])}"
    return ""


# --- In the background -----------------------------------------------------------


def automatic() -> bool:
    """KYO_SYNC_AUTO=0 leaves syncing to `kyo-cli sync now`."""
    return os.environ.get("KYO_SYNC_AUTO", "1") != "0"


def _due(db_path: Optional[Path]) -> bool:
    tried = parse_instant(_load_state(db_path).get("tried"))
    if tried is None:
        return True
    age = datetime.datetime.now(datetime.timezone.utc) - tried
    return not 0 <= age.total_seconds() < INTERVAL


class Worker:
    """Syncs a long-running server: soon after each write, and regularly for
    what other devices wrote. Several servers may share one catalogue; a
    regular look that another of them just made is skipped."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._db_path = db_path
        self._written = threading.Event()
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="kyo-sync", daemon=True)

    def start(self) -> None:
        store.on_commit.append(self._written.set)
        self._thread.start()

    def stop(self) -> None:
        store.on_commit.remove(self._written.set)
        self._stopped.set()
        self._written.set()
        self._thread.join(timeout=10)

    def _loop(self) -> None:
        while not self._stopped.is_set():
            wrote = self._written.is_set()
            if wrote:
                self._stopped.wait(SETTLE)
                self._written.clear()
            try:
                if configured(self._db_path) and (wrote or _due(self._db_path)):
                    if not self._stopped.is_set():
                        sync_now(self._db_path)
            except SyncError as e:
                _log.warning("Kyo sync: %s", e)
            except Exception:  # noqa: BLE001 - syncing must not end with one bug
                _log.exception("Kyo sync failed")
            self._written.wait(INTERVAL)


def _snapshot(bundle: Path) -> FrozenSet[Tuple[str, int, int]]:
    """What the bundle's files look like from outside, to notice a change."""
    seen = []
    for folder, folders, names in os.walk(bundle):
        folders[:] = [name for name in folders if not name.startswith(".")]
        for name in names:
            if name.startswith(".") or name.endswith(".!sync"):
                continue
            path = os.path.join(folder, name)
            try:
                stat = os.stat(path)
            except OSError:  # gone again, or a link to nowhere
                continue
            seen.append((path, stat.st_mtime_ns, stat.st_size))
    return frozenset(seen)


def _tell(db_path: Optional[Path], command: str) -> None:
    """Run the user's command for a problem: once for each, then once a day
    while it lasts."""
    message = problem(db_path)
    if not message and (old := store.outdated(db_path)):
        message = f"Kyo sync is out of date: {old}"
    state = _load_state(db_path)
    if not message:
        if state.get("told"):
            _save_state(db_path, told=None, told_at=None)
        return
    told_at = parse_instant(state.get("told_at"))
    now = datetime.datetime.now(datetime.timezone.utc)
    if state.get("told") == message and told_at:
        if now - told_at < datetime.timedelta(days=1):
            return
    try:
        subprocess.run(
            [command, "Kyo sync needs a look", message],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,  # stdout is for the command's JSON
            timeout=60,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as e:
        _log.warning("Kyo sync: %s didn't take the alert: %s", command, e)
        return
    _save_state(db_path, told=message, told_at=now_iso())


def watch(
    db_path: Optional[Path] = None,
    pull_every: float = INTERVAL,
    on_problem: Optional[str] = None,
    stopped: Optional[threading.Event] = None,
) -> None:
    """Sync until stopped: soon after any change to the bundle, whoever made
    it, and every `pull_every` seconds for what other devices pushed (0 for
    never, when this is the only device that pushes). For a machine where no
    agent keeps Kyo open, such as a server that another tool brings the notes
    to. After a failure it tries again, less and less often."""
    if not configured(db_path):
        raise SyncError("sync is not set up; see `kyo-cli sync setup` and `sync join`")
    stopped = stopped or threading.Event()
    bundle = store.bundle_dir(db_path)
    seen: Optional[FrozenSet[Tuple[str, int, int]]] = None
    next_try = 0.0
    failures = 0
    warned = False
    while not stopped.is_set() and configured(db_path):
        now = _snapshot(bundle)
        if seen is not None and now != seen:
            # Wait for the changes that belong with this one, but not forever.
            give_up = time.monotonic() + 60
            while not stopped.wait(SETTLE) and time.monotonic() < give_up:
                before, now = now, _snapshot(bundle)
                if now == before:
                    break
        if stopped.is_set():
            break
        if now != seen or time.monotonic() >= next_try:
            # Taken before the sync: a change during it is seen next time.
            seen = now
            try:
                result = sync_now(db_path)
            except Exception as e:  # noqa: BLE001 - keep going whatever it was
                expected = isinstance(e, SyncError)
                _log.warning("Kyo sync: %s", e, exc_info=not expected)
                failures += 1
                wait = min(60.0 * 2 ** (failures - 1), 900.0)
            else:
                failures = 0
                wait = pull_every or float("inf")
                if result["pushed"] or result["received"] or result["removed"]:
                    _log.info("Kyo sync: %s", json.dumps(result))
            next_try = time.monotonic() + wait
            if not warned and (old := store.outdated(db_path)):
                warned = True
                _log.warning("Kyo sync: %s", old)
            if on_problem:
                _tell(db_path, on_problem)
        stopped.wait(POLL)


def after_command(wrote: bool, db_path: Optional[Path] = None) -> bool:
    """Start a sync that outlives a CLI command, if the command wrote
    something or it is time to look for others' changes."""
    if not automatic() or not configured(db_path) or not (wrote or _due(db_path)):
        return False
    options: Dict[str, Any] = {"start_new_session": True}
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
        options = {"creationflags": flags}
    subprocess.Popen(
        [sys.executable, "-m", "kyo_mcp.cli", "sync", "now", "--background"],
        cwd=_data_dir(db_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **options,
    )
    return True


__all__ = [
    "SyncBlocked",
    "SyncError",
    "Worker",
    "after_command",
    "allow",
    "automatic",
    "configured",
    "join",
    "offer",
    "problem",
    "refusal",
    "refuse",
    "setup",
    "status",
    "stop",
    "sync_now",
    "watch",
]
