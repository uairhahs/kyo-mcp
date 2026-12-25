"""Inspect and settle one numbered sync conflict against a known file revision."""

import difflib
from pathlib import Path
from typing import Any

from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.bundle_format import KYO_CONFLICTS_KEY, replace_once
from kyo_mcp.common import GENERATOR, now_iso
from kyo_mcp.okf_schema import OKFConcept


def _describe(number: int, entry: dict[str, Any]) -> dict[str, Any]:
    result = {**entry, "number": number}
    if entry.get("field") == "body":
        result["diff"] = list(
            difflib.unified_diff(
                str(entry["kept"]).splitlines(True),
                str(entry["other"]).splitlines(True),
                fromfile="kept",
                tofile="other",
            )
        )
    return result


def resolve(
    node_id: str,
    number: int | None = None,
    *,
    choice: str | None = None,
    edit: str | None = None,
    revision: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    with store.locked(db_path):
        store.refresh(db_path)
        row = db.get_concept_by_id(node_id, db_path=db_path)
        if not row:
            raise ValueError(f"Unknown concept {node_id}")
        store._check_file(row, db_path)
        metadata = dict(row.get("metadata") or {})
        entries = metadata.pop(KYO_CONFLICTS_KEY, [])
        if not isinstance(entries, list) or not all(
            isinstance(e, dict) for e in entries
        ):
            raise ValueError("Malformed conflict list. Inspect the Markdown file.")
        if number is None:
            if choice or edit is not None:
                raise ValueError("Select a conflict number first.")
            return {
                "revision": row["file_stamp"]["sha256"],
                "conflicts": [_describe(n, e) for n, e in enumerate(entries, 1)],
            }
        if not 1 <= number <= len(entries):
            raise ValueError("Unknown conflict number. List conflicts again.")
        if not revision or (choice is None) == (edit is None):
            raise ValueError("Supply --expected-revision and either --take or --edit.")
        store.check_revision(row, revision)
        entry = entries.pop(number - 1)
        field = entry["field"]
        body = row.get("body_text") or ""
        changes: dict[str, Any] = {}
        if choice != "kept":
            value = edit if edit is not None else entry["other"]
            if field == "body":
                passage = entry["kept"]
                if not passage or not isinstance(value, str):
                    raise ValueError("Inspect this passage manually.")
                # The merge records whole lines, ending in a newline that the
                # body's last line may not have. Text for it is a line too.
                ends = body.endswith("\n")
                if value and passage.endswith("\n") and not value.endswith("\n"):
                    value += "\n"
                body = replace_once(
                    node_id, body if ends else f"{body}\n", passage, value
                )
                if not ends:
                    body = body.removesuffix("\n")
                if not body:
                    raise ValueError(
                        "This would empty the body. Supply replacement text."
                    )
            elif field in ("title", "description", "type", "resource", "stale_after"):
                if (
                    OKFConcept.model_validate(row).to_frontmatter().get(field)
                    != entry["kept"]
                ):
                    raise ValueError(
                        "This field has changed since the merge. Inspect it again."
                    )
                changes[field] = value
            elif field == "status" and isinstance(value, dict):
                if any(
                    row.get(k) != entry["kept"].get(k)
                    for k in ("status", "superseded_by")
                ):
                    raise ValueError("The lifecycle changed since the merge.")
                changes.update(
                    status=value.get("status", "stable"),
                    superseded_by=value.get("superseded_by"),
                )
            else:
                raise ValueError(
                    "Edit this field in the note first, then use --take kept. Deletions require delete_concept."
                )
            if field in ("title", "description", "type", "body"):
                changes["generated"] = {"by": GENERATOR, "at": now_iso()}
        if entries:
            metadata[KYO_CONFLICTS_KEY] = entries
        store.begin_action(f"Resolve {field} conflict in {node_id}", db_path)
        saved = store.save_concept(
            {**row, **changes, "metadata": metadata},
            body,
            db_path=db_path,
            _refresh=False,
        )
        return {"remaining": len(entries), "revision": saved["file_stamp"]["sha256"]}
