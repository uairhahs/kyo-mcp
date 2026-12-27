"""OKF v0.3 bundle tools: export the store as a standalone bundle, import a
bundle into the store, and check a bundle against the specification.

Section references (§) are to docs/SPEC.md. Kyo's store is itself a bundle
(kyo_mcp/store.py), so both export and import copy files byte for byte: an
imported file keeps its formatting until Kyo itself changes it. Assets
(files that aren't markdown, such as attester code or a `references/`
copy, §3.2 and §6.3) travel with the concepts. Export adds an `index.md`
per directory (§8) for progressive disclosure, and keeps the bundle
metadata (§8.1) of the store's own root `index.md`.
"""

import datetime
import json
import posixpath
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.bundle_format import (
    OKF_VERSION,
    RESERVED_FILENAMES,
    body_link_targets,
    concept_files,
    is_valid_kyo_id,
    link_label,
    one_line,
    path_derived_id,
    resolve_link,
)
from kyo_mcp.common import GENERATOR
from kyo_mcp.okf_schema import OKFConcept, parse_frontmatter, render_document
from kyo_mcp.vendor import okf_validate

EXPORT_MANIFEST = ".kyo-export.json"


def asset_files(root: Path) -> Iterable[Tuple[Path, str]]:
    """(file, path in the bundle) for every asset (§3.2): a file whose name
    doesn't end in `.md`, outside hidden files and directories, and not a
    symbolic link out of the bundle."""
    resolved_root = root.resolve()
    for file in sorted(root.rglob("*")):
        rel = file.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if file.suffix == ".md" or not file.is_file():
            continue
        if file.is_symlink() and not file.resolve().is_relative_to(resolved_root):
            continue
        yield file, rel.as_posix()


def root_metadata(root: Path) -> Dict[str, Any]:
    """The frontmatter of a bundle's root `index.md` (§8.1), or {}."""
    try:
        frontmatter, _ = parse_frontmatter((root / "index.md").read_text("utf-8"))
    except Exception:  # noqa: BLE001 - absent or unreadable: no metadata
        return {}
    return frontmatter if isinstance(frontmatter, dict) else {}


class BundleError(ValueError):
    """A bundle operation that can't proceed, such as exporting over files
    Kyo didn't write."""


# --- Export ------------------------------------------------------------------


def _clear_previous_export(out: Path) -> None:
    """Delete the files a previous Kyo export wrote, and nothing else."""
    manifest = json.loads((out / EXPORT_MANIFEST).read_text(encoding="utf-8"))
    root = out.resolve()
    parents: Set[Path] = set()
    for rel in manifest.get("files", []):
        target = (out / rel).resolve()
        if root in target.parents and target.name != EXPORT_MANIFEST:
            target.unlink(missing_ok=True)
            parent = target.parent
            while parent != root:
                parents.add(parent)
                parent = parent.parent
    for directory in sorted(parents, key=lambda p: len(p.parts), reverse=True):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()


def _index_document(
    directory: str,
    concepts: List[Tuple[str, Dict[str, Any]]],
    subdirs: List[str],
    metadata: Optional[Dict[str, Any]] = None,
) -> str:
    """An index.md (§8): concepts in this directory, then subdirectories.
    The bundle-root one carries `metadata` (§8.1) as its frontmatter."""
    lines: List[str] = []
    if concepts:
        lines += ["# Concepts", ""]
        for path, concept in sorted(
            concepts, key=lambda c: ((c[1].get("title") or c[0]).lower(), c[0])
        ):
            label = link_label(concept.get("title") or posixpath.basename(path))
            entry = f"* [{label}]({posixpath.basename(path)}.md)"
            description = one_line(concept.get("description"))
            lines.append(f"{entry} - {description}" if description else entry)
        lines.append("")
    if subdirs:
        lines += ["# Directories", ""]
        for subdir in sorted(subdirs):
            lines.append(f"* [{link_label(subdir)}]({subdir}/)")
        lines.append("")
    body = "\n".join(lines)
    if directory == "":
        # §8.1: the bundle-root index declares okf_version, and keeps the
        # rest of the bundle's metadata.
        return render_document({**(metadata or {}), "okf_version": OKF_VERSION}, body)
    return body


def export_bundle(
    out_dir: str, overwrite: bool = False, db_path: Optional[Path] = None
) -> Dict[str, Any]:
    """Write a standalone copy of the store to `out_dir`: its concepts and
    assets, with an index.md in every directory (§8). The root index.md
    keeps the bundle metadata (§8.1) of the store's own, if it has one.

    `out_dir` must be missing or empty, unless it holds a previous Kyo
    export and `overwrite` is set: then only the files that export wrote
    are replaced. Output is deterministic, so an unchanged catalogue
    exports to identical files. Returns counts plus the validation result.
    """
    out = Path(out_dir).expanduser()
    source = store.bundle_dir(db_path)
    resolved = out.resolve()
    if resolved == source or source in resolved.parents or resolved in source.parents:
        raise BundleError(
            f"{out} overlaps the store ({source}); choose another directory"
        )
    if out.exists() and not out.is_dir():
        raise BundleError(f"{out} exists and is not a directory")
    if out.exists() and any(out.iterdir()):
        if not (out / EXPORT_MANIFEST).exists():
            raise BundleError(
                f"{out} is not empty and is not a previous Kyo export; "
                "choose an empty directory"
            )
        if not overwrite:
            raise BundleError(
                f"{out} holds a previous Kyo export; pass overwrite to replace it"
            )
        _clear_previous_export(out)
    out.mkdir(parents=True, exist_ok=True)

    with store.locked(db_path):
        store.refresh(db_path)
        rows = {
            r["bundle_path"]: r
            for r in db.query_catalog(db_path=db_path)
            if r.get("bundle_path")
        }
        written: List[str] = []
        by_dir: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
        for file, path in concept_files(source):
            if path not in rows:
                continue  # failed to parse, so not part of the catalogue
            target = out / f"{path}.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(file.read_bytes())
            written.append(f"{path}.md")
            by_dir.setdefault(posixpath.dirname(path), []).append((path, rows[path]))

        for file, path in asset_files(source):
            target = out / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(file.read_bytes())
            written.append(path)

        bundle_meta = root_metadata(source)

    directories: Set[str] = {""}
    for path in written:
        parent = posixpath.dirname(path)
        while parent:
            directories.add(parent)
            parent = posixpath.dirname(parent)
    for directory in sorted(directories):
        subdirs = sorted(
            posixpath.basename(d)
            for d in directories
            if d and posixpath.dirname(d) == directory
        )
        index = out / directory / "index.md"
        index.parent.mkdir(parents=True, exist_ok=True)
        metadata = bundle_meta if directory == "" else None
        index.write_text(
            _index_document(directory, by_dir.get(directory, []), subdirs, metadata),
            encoding="utf-8",
        )
        written.append(posixpath.join(directory, "index.md"))

    # No timestamp: re-exporting an unchanged catalogue must produce
    # byte-identical files, so a bundle kept in git only shows real changes.
    (out / EXPORT_MANIFEST).write_text(
        json.dumps(
            {
                "generator": GENERATOR,
                "okf_version": OKF_VERSION,
                "files": sorted(written),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return {
        "bundle": str(out),
        "concepts": sum(len(v) for v in by_dir.values()),
        "index_files": len(directories),
        "validation": validate_bundle(str(out)),
    }


# --- Import ------------------------------------------------------------------


def import_bundle(bundle_dir: str, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Copy an OKF bundle's concept files and assets into the store, byte
    for byte, at the same paths, then index them.

    A file is the same concept as one already in the store if it has the
    same id: its `x-kyo-id`, else the id derived from its path. Such a file
    replaces the stored one. A file whose path holds a different concept,
    or whose `x-kyo-id` is used at another path, is skipped and reported, as
    is a file that isn't a concept document. As a consumer must (§11),
    unknown types and keys, missing index files, and broken links are
    accepted. `index.md` and `log.md` aren't concepts and aren't copied.
    An asset is copied unless the store holds a different file at its
    path, which is kept and reported in `skipped`.
    """
    root = Path(bundle_dir).expanduser()
    if not root.is_dir():
        raise BundleError(f"{root} is not a directory")
    target_root = store.bundle_dir(db_path)
    # Held throughout, so another process can't write between the checks
    # below and the copy.
    with store.locked(db_path):
        return _import_files(root, target_root, db_path)


def _import_files(
    root: Path, target_root: Path, db_path: Optional[Path]
) -> Dict[str, Any]:
    store.refresh(db_path)
    store.begin_action(f"Import the bundle {root.name}", db_path)
    by_path = {
        r["bundle_path"]: r
        for r in db.query_catalog(db_path=db_path)
        if r.get("bundle_path")
    }
    path_of = {r["id"]: p for p, r in by_path.items()}

    created = updated = unchanged = 0
    skipped: List[Dict[str, str]] = []
    imported: List[str] = []
    for file, path in concept_files(root):
        data = file.read_bytes()
        try:
            concept, _ = OKFConcept.from_markdown(data.decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - reported per file
            skipped.append({"path": f"{path}.md", "reason": str(e).splitlines()[0]})
            continue
        node_id = concept.id if is_valid_kyo_id(concept.id) else path_derived_id(path)
        occupant = by_path.get(path)
        if occupant and occupant["id"] != node_id:
            skipped.append(
                {
                    "path": f"{path}.md",
                    "reason": "the store already has a different concept "
                    f"({occupant['id']}) at this path",
                }
            )
            continue
        if path_of.get(node_id, path) != path:
            skipped.append(
                {
                    "path": f"{path}.md",
                    "reason": f"{node_id} is already in the store at "
                    f"{path_of[node_id]}.md",
                }
            )
            continue
        dest = target_root / f"{path}.md"
        if dest.exists() and dest.read_bytes() == data:
            unchanged += 1
        else:
            store.write_file(dest, data)
            if occupant:
                updated += 1
            else:
                created += 1
        path_of[node_id] = path
        imported.append(path)

    assets = 0
    for file, path in asset_files(root):
        data = file.read_bytes()
        dest = target_root / path
        if dest.exists() and dest.read_bytes() != data:
            skipped.append(
                {"path": path, "reason": "the store already has a different file here"}
            )
            continue
        if not dest.exists():
            store.write_file(dest, data)
        assets += 1

    report = store.refresh(db_path)
    indexed = {
        r["bundle_path"]
        for r in db.query_catalog(db_path=db_path)
        if r.get("bundle_path")
    }
    broken = []
    for path in imported:
        row = db.find_concept_by_bundle_path(path, db_path=db_path)
        for href in body_link_targets((row or {}).get("body_text") or ""):
            target = resolve_link(href, path)
            if target is not None and target not in indexed:
                broken.append({"from": f"{path}.md", "to": href})
    return {
        "bundle": str(root),
        "store": str(target_root),
        "concepts": len(imported),
        "assets": assets,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "broken_links": broken,
        "skipped": skipped,
        "warnings": report["warnings"],
    }


# --- Validation --------------------------------------------------------------


# Kyo's own finding code, apart from the validator's (E, W and I).
NOT_UTF8 = "K001"
_SCHEME_ACTOR = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:\S.*")


class _BundlePath(type(Path())):
    """A path in a bundle being checked. Text that isn't UTF-8 is read with
    replacement characters, and noted in `undecodable` (file -> line), which
    every path made from this one shares."""

    undecodable: Dict[str, int]

    def with_segments(self, *segments: Any) -> "_BundlePath":
        path = type(self)(*segments)
        path.undecodable = self.undecodable
        return path

    def read_text(self, *args: Any, **kwargs: Any) -> str:
        try:
            return super().read_text(*args, **kwargs)
        except UnicodeDecodeError as e:
            self.undecodable[str(self)] = e.object.count(b"\n", 0, e.start) + 1
            return super().read_text(encoding="utf-8", errors="replace")


class _Checker(okf_validate.Checker):
    """The specification's validator, which is vendored unmodified, without
    two of its reported bugs. Remove each part once upstream fixes it:

    - a file that isn't UTF-8 stops the whole run
      (open-knowledge-format/open-knowledge-format#21)
    - an actor whose id has a space gets W103, though an id is an opaque
      string, §7 (open-knowledge-format/open-knowledge-format#22)
    """

    def __init__(self, bundle: Path, now: datetime.datetime) -> None:
        root = _BundlePath(bundle)
        root.undecodable = self.undecodable = {}
        super().__init__(root, now)

    def run(self) -> None:
        super().run()
        # What else was found in such a file is about the replaced text.
        bad = {
            Path(file).relative_to(self.bundle).as_posix(): line
            for file, line in self.undecodable.items()
        }
        self.findings = [f for f in self.findings if f.path not in bad]
        for path, line in sorted(bad.items()):
            self.error(
                self.bundle / path, line, NOT_UTF8, "not valid UTF-8 (section 4)"
            )

    def check_actor(self, path: Path, field: str, value: Any) -> None:
        if not (isinstance(value, str) and _SCHEME_ACTOR.fullmatch(value)):
            super().check_actor(path, field, value)


def validate_bundle(
    bundle_dir: str, now: Optional[datetime.datetime] = None
) -> Dict[str, Any]:
    """Check a bundle against OKF v0.3 with the specification's own
    validator (kyo_mcp/vendor/okf_validate.py, from the OKF repository),
    corrected for two of its bugs (_Checker).

    Errors break conformance (§11.1): a file that isn't UTF-8, frontmatter that isn't a YAML mapping
    or repeats a key, frontmatter on an `index.md` below the root or on a
    `log.md`, and log date headings that aren't YYYY-MM-DD. Warnings are
    values that don't follow the other sections, such as a malformed
    timestamp, a path field that resolves nowhere, or a markdown file that
    isn't a concept (§3.2). Info needs no fix: a stale concept, a review
    older than the last change (finding I204), extension keys without the
    `x-` prefix. Every finding has a `code`, `path`, `line` and `message`.
    """
    root = Path(bundle_dir).expanduser()
    if not root.is_dir():
        raise BundleError(f"{root} is not a directory")
    checker = _Checker(
        root.resolve(), now or datetime.datetime.now(datetime.timezone.utc)
    )
    checker.run()
    findings = {"error": [], "warning": [], "info": []}
    for finding in checker.findings:
        findings[finding.level].append(
            {
                "path": finding.path,
                "line": finding.line,
                "code": finding.code,
                "message": finding.message,
            }
        )
    not_concepts = sum(f["code"] == "W120" for f in findings["warning"]) + sum(
        f["code"] == NOT_UTF8 and Path(f["path"]).name not in RESERVED_FILENAMES
        for f in findings["error"]
    )
    concepts = sum(1 for _ in concept_files(root)) - not_concepts
    return {
        "conformant": not findings["error"],
        "okf_version": OKF_VERSION,
        "declared_version": checker.okf_version,
        "files_checked": checker.files_checked,
        "concepts": concepts,
        "errors": findings["error"],
        "warnings": findings["warning"],
        "info": findings["info"],
    }


__all__ = [
    "BundleError",
    "EXPORT_MANIFEST",
    "RESERVED_FILENAMES",
    "export_bundle",
    "import_bundle",
    "validate_bundle",
]
