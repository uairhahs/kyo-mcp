"""Inspect a historical note and restore its body, or recreate a deleted note."""

import difflib
import hashlib
import json
from pathlib import Path
from typing import Any

from kyo_mcp import database as db
from kyo_mcp import merge, store, sync
from kyo_mcp.bundle_format import is_valid_bundle_path
from kyo_mcp.common import GENERATOR, now_iso


def recover(
    node_id: str,
    at: str,
    *,
    show: bool = False,
    apply: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    repo = sync._Repo(db_path, interactive=False)
    if not repo.path.is_dir():
        raise ValueError("No history. Run kyo-cli history init to start recording.")
    if not at or at.startswith("-"):
        raise ValueError("Supply a history revision.")
    commit = repo.commit_id(at)
    if not commit:
        raise ValueError(f"Unknown revision: {at}")
    files = repo.files(commit, markdown_only=True)
    snapshot = merge._read(files)
    note = snapshot.notes.get(node_id)
    if not note:
        raise ValueError(f"{node_id} was not a readable concept at {at}")
    result: dict[str, Any] = {
        "id": node_id,
        "commit": commit,
        "historical_path": note.path,
    }
    if show:
        return {**result, "markdown": files[note.path + ".md"].decode()}

    with store.locked(db_path):
        store.refresh(db_path)
        current = db.get_concept_by_id(node_id, db_path=db_path)
        paths = {
            r["id"]: r["bundle_path"]
            for r in db.query_catalog(db_path=db_path, include_body=False)
        }
        path = paths.setdefault(node_id, note.path)
        file = store.concept_file(path, db_path)
        if (
            not is_valid_bundle_path(path)
            or not file.resolve().is_relative_to(repo.bundle.resolve())
            or file.is_symlink()
        ):
            raise ValueError("Cannot restore to this path.")
        if current:
            store._check_file(current, db_path)
        elif file.exists():
            raise ValueError(f"{path}.md is already taken")
        relocated = merge._relocator(snapshot, snapshot, paths)(node_id)
        before = (current or {}).get("body_text") or ""
        after = relocated.body
        if not after and current:
            raise ValueError(
                "The historical body is empty. Use history show to inspect it."
            )
        stamp = (current or {}).get("file_stamp")
        key = json.dumps(
            [
                commit,
                node_id,
                path,
                stamp and stamp["sha256"],
                after,
                relocated.links,
                relocated.concept.to_frontmatter(),
            ],
            default=str,
            sort_keys=True,
        )
        token = hashlib.sha256(key.encode()).hexdigest()
        result.update(
            path=path,
            action="body" if current else "recreate",
            diff=list(
                difflib.unified_diff(
                    before.splitlines(True),
                    after.splitlines(True),
                    fromfile="current",
                    tofile=commit,
                )
            ),
            applied=False,
        )
        if apply is None:
            return {**result, "preview": token}
        if token != apply:
            raise ValueError("Restore preview changed. Preview again before applying.")
        if current and before == after:
            return result
        store.begin_action(f"Restore {node_id} from {commit[:12]}", db_path)
        if current:
            store.update_concept(
                node_id,
                {"generated": {"by": GENERATOR, "at": now_iso()}},
                after,
                db_path,
                expected_revision=stamp["sha256"] if stamp else None,
            )
        else:
            data = relocated.concept.model_dump()
            data.update(id=node_id, bundle_path=path)
            store.save_concept(
                data,
                after,
                create=True,
                kyo_links=relocated.links,
                db_path=db_path,
                _refresh=False,
            )
        return {**result, "applied": True}
