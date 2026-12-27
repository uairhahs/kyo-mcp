"""Upgrade a bundle from OKF v0.2 to v0.3, following the specification's
migration notes (docs/SPEC.md §13).

Each step changes only what v0.3 reads differently, and a file is written
only if one of its values changed:

1. The bundle-root `index.md` declares `okf_version: "0.3"` (§8.1). Its
   other frontmatter (title, description, license, extensions) is kept.
2. A bare path field that resolves only from the bundle root, through the
   v0.2 fallback that a v0.3 bundle loses, gets a leading `/` (§6.2).
3. A `log.md` loses its frontmatter (§9).
4. A scalar `tags` becomes a list of one: consumers never split it at
   commas (§11.2), so a comma-separated value stays one tag, as it is read.
5. A date-time without an offset, which v0.3 doesn't accept, is read as
   UTC and gets a `Z` (§5).
6. Kyo's own keys move to their `x-kyo-` names (§4.1): `kyo_id`,
   `kyo_links` and `ontology` become `x-kyo-id`, `x-kyo-links` and
   `x-kyo-ontology`, in place.
7. The placeholder sources Kyo 0.2 wrote, which name nothing a consumer
   can follow (§5.1), are repaired: `kyo-cli` (kyo-cli's create_concept)
   is dropped, since `generated.by` already names the producer, and
   `hindsight` (a materialized memory) becomes a `hindsight:<bank>/<id>`
   URI naming the memory.

Step 5 of §13 (adding `superseded_by`) needs a person's judgment, so it is
not automatic. The report lists the trust tiers v0.3 reads lower (§13,
step 7): concepts whose every review predates their last change (§5.3).
"""

import os
import posixpath
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from kyo_mcp.bundle_format import (
    KYO_LINKS_KEY,
    LEGACY_LINKS_KEY,
    OKF_VERSION,
    allows_root_fallback,
    concept_files,
    declared_version,
)
from kyo_mcp.okf_schema import (
    KYO_ID_KEY,
    KYO_ONTOLOGY_KEY,
    blank,
    current_verifications,
    normalize_instant,
    parse_frontmatter,
    render_document,
)

LEGACY_KEY_NAMES = {
    "kyo_id": KYO_ID_KEY,
    LEGACY_LINKS_KEY: KYO_LINKS_KEY,
    "ontology": KYO_ONTOLOGY_KEY,
}
_URL_SCHEME_CHARS = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-"
)


def _has_scheme(value: str) -> bool:
    head, sep, _ = value.partition(":")
    return bool(sep) and head[:1].isalpha() and set(head) <= _URL_SCHEME_CHARS


def _rename_keys(meta: Dict[str, Any], changes: List[str]) -> Dict[str, Any]:
    """Step 6: Kyo's legacy keys to their x- names, keeping key order. A
    legacy key whose x- name is already present is dropped: readers take
    the x- value."""
    out: Dict[str, Any] = {}
    for key, value in meta.items():
        new = LEGACY_KEY_NAMES.get(key)
        if new and (key != "ontology" or isinstance(value, dict)):
            changes.append(f"{key} -> {new}")
            if new not in meta:
                out[new] = value
            continue
        out[key] = value
    return out


def _fix_instant(holder: Any, key: str, label: str, changes: List[str]) -> None:
    if not isinstance(holder, dict) or not isinstance(holder.get(key), str):
        return
    fixed = normalize_instant(holder[key])
    if fixed != holder[key]:
        changes.append(f"{label}: {holder[key]} -> {fixed}")
        holder[key] = fixed


def _fix_instants(meta: Dict[str, Any], changes: List[str]) -> None:
    """Step 5: every §5 timestamp key."""
    _fix_instant(meta, "stale_after", "stale_after", changes)
    _fix_instant(meta.get("generated"), "at", "generated.at", changes)
    windows = [("usage_window", meta.get("usage_window"))]
    verified = meta.get("verified")
    for i, event in enumerate(verified if isinstance(verified, list) else [verified]):
        _fix_instant(event, "at", f"verified[{i}].at", changes)
    sources = meta.get("sources")
    for i, entry in enumerate(sources if isinstance(sources, list) else [sources]):
        _fix_instant(entry, "last_modified", f"sources[{i}].last_modified", changes)
        if isinstance(entry, dict):
            windows.append((f"sources[{i}].usage_window", entry.get("usage_window")))
    for label, window in windows:
        for end in ("from", "to"):
            _fix_instant(window, end, f"{label}.{end}", changes)


def _root_relative(value: str, file: Path, root: Path) -> Optional[str]:
    """Step 2: `/value` if a bare path field resolves only from the bundle
    root, else None."""
    if (
        not value
        or value.startswith("/")
        or _has_scheme(value)
        or any(ch.isspace() for ch in value)
    ):
        return None
    clean = value.split("#", 1)[0].split("?", 1)[0]
    here = Path(os.path.normpath(file.parent / clean))
    if here.exists():
        return None
    rooted = Path(os.path.normpath(root / clean))
    if rooted.is_relative_to(root) and rooted.exists():
        return f"/{posixpath.normpath(value)}"
    return None


def _fix_paths(
    meta: Dict[str, Any], file: Path, root: Path, changes: List[str]
) -> None:
    def fix(holder: Any, key: str, label: str) -> None:
        if not isinstance(holder, dict) or not isinstance(holder.get(key), str):
            return
        fixed = _root_relative(holder[key].strip(), file, root)
        if fixed:
            changes.append(f"{label}: {holder[key]} -> {fixed}")
            holder[key] = fixed

    for key in ("resource", "superseded_by", "computation"):
        fix(meta, key, key)
    sources = meta.get("sources")
    for i, entry in enumerate(sources if isinstance(sources, list) else [sources]):
        fix(entry, "resource", f"sources[{i}].resource")
    for key in ("executor", "attester"):
        fix(meta.get(key), "resource", f"{key}.resource")


def _fix_kyo_sources(meta: Dict[str, Any], changes: List[str]) -> None:
    """Step 7."""
    sources = meta.get("sources")
    if not isinstance(sources, list):
        return
    bank = os.environ.get("HINDSIGHT_BANK", "kyo")
    kept = []
    for entry in sources:
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if resource == "kyo-cli" and entry.get("id") in (None, "kyo-cli"):
            changes.append("sources: dropped the kyo-cli placeholder")
            continue
        if resource == "hindsight" and entry.get("id"):
            entry = {
                **entry,
                "id": "hindsight",
                "resource": f"hindsight:{bank}/{entry['id']}",
            }
            changes.append(f"sources: hindsight -> {entry['resource']}")
        kept.append(entry)
    if kept != sources:
        if kept:
            meta["sources"] = kept
        else:
            del meta["sources"]


def _upgrade_concept(
    meta: Dict[str, Any], file: Path, root: Path, fallback: bool
) -> Tuple[Dict[str, Any], List[str]]:
    changes: List[str] = []
    meta = _rename_keys(meta, changes)
    tags = meta.get("tags")
    if isinstance(tags, str) and tags.strip():
        meta["tags"] = [tags]
        changes.append(f"tags: {tags!r} -> [{tags!r}]")
    _fix_instants(meta, changes)
    _fix_kyo_sources(meta, changes)
    if fallback:
        _fix_paths(meta, file, root, changes)
    return meta, changes


def _split(file: Path) -> Tuple[Optional[Any], str]:
    try:
        return parse_frontmatter(file.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        return None, ""


def _split_index(index: Path) -> Tuple[Dict[str, Any], str]:
    """The root index.md's metadata and text; empty if there is no file. One
    that can't be read is an error, not empty: it is about to be rewritten."""
    if not index.exists():
        return {}, ""
    try:
        meta, body = parse_frontmatter(index.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        raise ValueError(f"{index} can't be read, so nothing was changed: {e}") from e
    if meta is not None and not isinstance(meta, dict):
        raise ValueError(
            f"{index} can't be read, so nothing was changed: its frontmatter "
            "is not a mapping"
        )
    return dict(meta or {}), body


def upgrade_bundle(
    bundle_dir: str,
    write: bool = False,
    title: Optional[str] = None,
    description: Optional[str] = None,
) -> Dict[str, Any]:
    """Upgrade a bundle to OKF v0.3 (see the module docstring). Without
    `write`, nothing is changed: the report says what would be. `title`
    and `description` are set on the root index.md (§8.1) only where it
    has none. Concepts and logs that don't parse are left alone; a root
    index.md that doesn't is a ValueError, with nothing changed."""
    root = Path(bundle_dir).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"{root} is not a directory")
    index = root / "index.md"
    root_meta, body_of_index = _split_index(index)
    declared = declared_version(root)
    fallback = allows_root_fallback(declared)
    files: List[Dict[str, Any]] = []
    writes: List[Tuple[Path, str]] = []
    trust_lost: List[str] = []

    for file, path in concept_files(root):
        meta, body = _split(file)
        if not isinstance(meta, dict) or blank(meta.get("type")):
            continue  # not a concept (§3.2), or unreadable
        upgraded, changes = _upgrade_concept(dict(meta), file, root, fallback)
        # Under v0.2 every review counted; v0.3 counts only those made at
        # or after generated.at (§5.3). Checked on the upgraded values, as
        # a date-time repaired above becomes comparable.
        verified = upgraded.get("verified")
        if current_verifications(verified) and not current_verifications(
            verified, upgraded.get("generated")
        ):
            trust_lost.append(f"{path}.md")
        if changes:
            files.append({"path": f"{path}.md", "changes": changes})
            writes.append((file, render_document(upgraded, body)))

    for log in sorted(root.rglob("log.md")):
        rel = log.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        meta, body = _split(log)
        if meta is not None:
            files.append({"path": rel.as_posix(), "changes": ["frontmatter removed"]})
            writes.append((log, body.lstrip("\n")))

    index_changes = []
    if root_meta.get("okf_version") != OKF_VERSION:
        index_changes.append(
            f"okf_version: {root_meta.get('okf_version')!r} -> {OKF_VERSION!r}"
        )
    for key, value in (("title", title), ("description", description)):
        if value and blank(root_meta.get(key)):
            index_changes.append(f"{key}: {value!r}")
    if index_changes:
        new_meta: Dict[str, Any] = {"okf_version": OKF_VERSION}
        if title and blank(root_meta.get("title")):
            new_meta["title"] = title
        if description and blank(root_meta.get("description")):
            new_meta["description"] = description
        for key, value in root_meta.items():
            new_meta.setdefault(key, value)
        new_meta["okf_version"] = OKF_VERSION
        if not index.exists():
            index_changes.insert(0, "created")
        files.insert(0, {"path": "index.md", "changes": index_changes})
        writes.insert(0, (index, render_document(new_meta, body_of_index)))

    if write:
        from kyo_mcp.store import write_file

        for file, text in writes:
            write_file(file, text)
    return {
        "bundle": str(root),
        "declared_version": declared,
        "okf_version": OKF_VERSION,
        "written": write,
        "files_changed": len(writes),
        "files": files,
        "trust_lost": trust_lost,
    }


__all__ = ["upgrade_bundle"]
