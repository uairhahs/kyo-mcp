"""Merge two devices' copies of a bundle, given the version both started from.

A pure function: three `{file path: bytes}` mappings in, one out. It reads
no disk, database or git, and gives the same answer whichever copy is called
"ours".

Git's own merge works on lines, so two devices that each add a tag or a
review conflict, and the conflict markers it writes break the frontmatter.
This one works on concepts:

- A concept is followed by its id, not its path, so an edit on one device
  meets a move on the other, and links are rewritten to the final paths.
- Lists (tags, sources, reviews, links) take both sides' additions and
  removals. Other fields take whichever side changed.
- Bodies merge by line. Additions at the same place are both kept.
- When both sides changed the same thing, the newer version stays in place
  and the other is kept in the concept's `x-kyo-conflicts`, for someone to
  settle. An edit wins over a deletion. Nothing is dropped silently.
- A review counts only for the text its reviewer read (§5.3), so a body
  that neither side has seen gets a new `generated` stamp.
"""

import dataclasses
import datetime
import hashlib
import json
import posixpath
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from kyo_mcp.bundle_format import (
    KYO_CONFLICTS_KEY,
    KYO_LINKS_KEY,
    LEGACY_LINKS_KEY,
    RESERVED_FILENAMES,
    allows_root_fallback,
    available_id,
    declared_version_in,
    is_valid_kyo_id,
    path_derived_id,
    resolve_link,
    rewrite_body_links,
    rewrite_link,
    slugify,
    strip_links_block,
)
from kyo_mcp.common import GENERATOR, parse_instant
from kyo_mcp.database import content_revision
from kyo_mcp.okf_schema import (
    OKFConcept,
    blank,
    carry_reviews,
    current_verifications,
)
from kyo_mcp.store import moved_path_fields, normalized_links, render_concept

Files = Dict[str, bytes]
Conflict = Dict[str, Any]

_CONTENT = ("type", "title", "description")
_OLDEST = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)


@dataclasses.dataclass(frozen=True)
class _Note:
    path: str  # without .md
    data: bytes  # empty when it must be written out again
    concept: OKFConcept
    body: str
    links: List[Dict[str, str]]

    def state(self) -> Any:
        return self.concept.to_frontmatter(), self.body, self.links


@dataclasses.dataclass
class _Side:
    notes: Dict[str, _Note]  # by id
    others: Files  # everything that isn't a readable concept
    root_fallback: bool


@dataclasses.dataclass
class MergeResult:
    files: Files
    conflicted: List[str]  # ids of concepts given a new x-kyo-conflicts entry
    restored: List[str]  # ids deleted on one side, kept for the other's edit
    renamed: Dict[str, str]  # file given another name because two wanted it


# --- Reading a side ------------------------------------------------------------


def _is_concept_path(name: str) -> bool:
    parts = name.split("/")
    return (
        name.endswith(".md")
        and not any(part.startswith(".") for part in parts)
        and parts[-1].lower() not in RESERVED_FILENAMES
    )


def _read(files: Files, base: Optional[_Side] = None) -> _Side:
    parsed: Dict[str, Tuple[bytes, OKFConcept, str]] = {}
    others: Files = {}
    claims: Dict[str, List[str]] = {}
    for name, data in sorted(files.items()):
        if not _is_concept_path(name):
            others[name] = data
            continue
        try:
            concept, body = OKFConcept.from_markdown(data.decode("utf-8"))
        except Exception:  # noqa: BLE001 - unreadable: merged as a plain file
            others[name] = data
            continue
        path = name[: -len(".md")]
        parsed[path] = (data, concept, body)
        if is_valid_kyo_id(concept.id):
            claims.setdefault(concept.id, []).append(path)

    # A copied file has the original's id. The original is the one at the
    # path the id had before; failing that, `a.md` and not `a-copy.md`.
    owner: Dict[str, str] = {}
    for node_id, paths in claims.items():
        before = base.notes.get(node_id) if base else None
        owner[node_id] = (
            before.path
            if before and before.path in paths
            else min(paths, key=lambda p: (len(p), p))
        )
    notes: Dict[str, _Note] = {}
    reserved = set(owner)
    for path, (data, concept, body) in parsed.items():
        node_id = concept.id
        if not is_valid_kyo_id(node_id) or owner[node_id] != path:
            node_id = available_id(path, reserved)
            reserved.add(node_id)
            if concept.id or node_id != path_derived_id(
                path
            ):  # a copy: give it an id of its own
                concept, data = concept.model_copy(update={"id": node_id}), b""
        links = concept.metadata.pop(KYO_LINKS_KEY, None)
        legacy = concept.metadata.pop(LEGACY_LINKS_KEY, None)
        notes[node_id] = _Note(
            path,
            data,
            concept,
            strip_links_block(body),
            normalized_links(links if links is not None else legacy),
        )
    index = files.get("index.md", b"").decode("utf-8", "replace")
    return _Side(notes, others, allows_root_fallback(declared_version_in(index)))


def concept_ids(files: Files) -> Set[str]:
    return set(_read(files).notes)


# --- Three-way values ----------------------------------------------------------


def _key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)


def _merge_list(base: List[Any], new: List[Any], old: List[Any]) -> List[Any]:
    """Both sides' additions and removals, in the newer side's order."""
    in_base, in_new, in_old = ({_key(v) for v in vs} for vs in (base, new, old))
    kept = [v for v in new if _key(v) in in_old or _key(v) not in in_base]
    return kept + [v for v in old if _key(v) not in in_base | in_new]


def _merge_value(
    field: str, base: Any, new: Any, old: Any, conflicts: List[Conflict]
) -> Any:
    """One field, or None if it ends up absent. `new` is the newer side's."""
    base, new, old = (None if blank(v) else v for v in (base, new, old))
    if new == old or old == base:
        return new
    if new == base:
        return old
    if all(v is None or isinstance(v, list) for v in (base, new, old)):
        return _merge_list(base or [], new or [], old or [])
    if isinstance(new, dict) and isinstance(old, dict):
        base = base if isinstance(base, dict) else {}
        merged = {
            k: _merge_value(
                f"{field}.{k}", base.get(k), new.get(k), old.get(k), conflicts
            )
            for k in [*new, *(k for k in old if k not in new)]
        }
        return {k: v for k, v in merged.items() if v is not None}
    if new is None:  # a removal gives way to an edit
        new, old = old, new
    conflicts.append({"field": field, "kept": new, "other": old})
    return new


# --- Bodies --------------------------------------------------------------------


def _common_regions(
    base: Sequence[str], a: Sequence[str], b: Sequence[str]
) -> List[Tuple[int, int, int, int]]:
    """(start in base, in a, in b, length) of each run of lines that all
    three have, then an empty one at the end."""
    in_a = SequenceMatcher(None, base, a, autojunk=False).get_matching_blocks()
    in_b = SequenceMatcher(None, base, b, autojunk=False).get_matching_blocks()
    out = []
    i = j = 0
    while i < len(in_a) and j < len(in_b):
        x, y = in_a[i], in_b[j]
        start = max(x.a, y.a)
        end = min(x.a + x.size, y.a + y.size)
        if start < end:
            out.append((start, x.b + start - x.a, y.b + start - y.a, end - start))
        if x.a + x.size < y.a + y.size:
            i += 1
        else:
            j += 1
    return [*out, (len(base), len(a), len(b), 0)]


def _join_additions(first: List[str], second: List[str]) -> List[str]:
    """Two passages added at the same place, one after the other. They are
    kept as separate paragraphs, unless both are lines of one list."""
    blank_lines = any(not line.strip() for line in first + second)
    touching = first[-1].strip() and second[0].strip()
    return first + (["\n"] if blank_lines and touching else []) + second


def _merge_body(
    base: Optional[str], new: str, old: str, conflicts: List[Conflict]
) -> str:
    if new == old or old == base:
        return new
    if new == base:
        return old
    if base is None:  # written separately on both devices: nothing to align
        conflicts.append({"field": "body", "kept": new, "other": old})
        return new

    def lines(text: str) -> List[str]:
        # A missing final newline would read as a change to the last line.
        # Only "\n" ends a line: splitlines() also cuts at form feeds.
        text = text if text.endswith("\n") or not text else f"{text}\n"
        return [f"{line}\n" for line in text.split("\n")[:-1]]

    base_lines, new_lines, old_lines = lines(base), lines(new), lines(old)
    out: List[str] = []
    at_base = at_new = at_old = 0
    for in_base, in_new, in_old, size in _common_regions(
        base_lines, new_lines, old_lines
    ):
        was = base_lines[at_base:in_base]
        ours, theirs = new_lines[at_new:in_new], old_lines[at_old:in_old]
        if ours == theirs or theirs == was:
            out += ours
        elif ours == was:
            out += theirs
        elif not was and not (
            {line.strip() for line in ours} & {line.strip() for line in theirs} - {""}
        ):
            out += _join_additions(theirs, ours)  # oldest first
        else:
            if not ours:  # a removal gives way to an edit
                ours, theirs = theirs, ours
            out += ours
            conflicts.append(
                {"field": "body", "kept": "".join(ours), "other": "".join(theirs)}
            )
        out += new_lines[in_new : in_new + size]
        at_base, at_new, at_old = in_base + size, in_new + size, in_old + size
    merged = "".join(out)
    for text in (new, old):
        if merged == "".join(lines(text)):
            return text
    return merged


# --- One concept ---------------------------------------------------------------


def _age(note: _Note) -> Tuple[datetime.datetime, str, str]:
    """Orders two versions by when their content was written. The text, then
    the path, breaks a tie, so every device picks the same one."""
    generated = note.concept.generated
    at = parse_instant(generated.at if generated else None)
    return at or _OLDEST, _key(note.state()), note.path


def _content(fields: Dict[str, Any], body: str) -> Any:
    return [fields.get(k) or None for k in _CONTENT], body.rstrip("\n")


def _stamp(now: datetime.datetime, reviews: List[Any]) -> Dict[str, str]:
    """`generated` for text no one has reviewed: later than every review,
    even one from a device whose clock is ahead."""
    times = [parse_instant(r.get("at")) for r in reviews if isinstance(r, dict)]
    latest = max((t for t in times if t), default=_OLDEST)
    if latest >= now:
        now = latest + datetime.timedelta(seconds=1)
    at = now.astimezone(datetime.timezone.utc).replace(microsecond=0)
    if at <= latest:
        at += datetime.timedelta(seconds=1)
    return {"by": GENERATOR, "at": at.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _merge_note(
    base: Optional[_Note], ours: _Note, theirs: _Note, now: datetime.datetime
) -> Tuple[_Note, bool]:
    """Two changed versions of one concept as one, and whether they
    conflicted. All three are already written for the same path."""
    new, old = sorted((ours, theirs), key=_age, reverse=True)
    was_fields = base.concept.to_frontmatter() if base else {}
    new_fields, old_fields = new.concept.to_frontmatter(), old.concept.to_frontmatter()
    conflicts: List[Conflict] = []

    # A status and the replacement it names are one decision.
    def lifecycle(fields: Dict[str, Any]) -> Any:
        keys = ("status", "superseded_by")
        return {k: fields[k] for k in keys if not blank(fields.get(k))}

    was_life, new_life, old_life = map(lifecycle, (was_fields, new_fields, old_fields))
    life = old_life if new_life == was_life else new_life
    if new_life != was_life and old_life not in (was_life, new_life):
        conflicts.append({"field": "status", "kept": new_life, "other": old_life})

    apart = {"status", "superseded_by", "generated", "verified", KYO_CONFLICTS_KEY}
    fields: Dict[str, Any] = {}
    for key in [*new_fields, *(k for k in old_fields if k not in new_fields)]:
        if key == "status":
            fields.update(life)
        if key not in apart:
            fields[key] = _merge_value(
                key,
                was_fields.get(key),
                new_fields.get(key),
                old_fields.get(key),
                conflicts,
            )
    body = _merge_body(base.body if base else None, new.body, old.body, conflicts)

    def items(source: Dict[str, Any], key: str) -> List[Any]:
        value = source.get(key)
        return value if isinstance(value, list) else []

    def merged_items(key: str) -> List[Any]:
        return _merge_list(
            *(items(f, key) for f in (was_fields, new_fields, old_fields))
        )

    reviews = merged_items("verified")
    content = _content(fields, body)
    if content == _content(new_fields, new.body):
        source, other = new_fields, old_fields
    elif content == _content(old_fields, old.body):
        source, other = old_fields, new_fields
    else:
        source, other = None, None
    if source is None or other is None:
        generated: Any = _stamp(now, reviews)
    else:
        generated = source.get("generated")
        if content != _content(other, new.body if other is new_fields else old.body):
            # Reviews made of the text that wasn't kept don't vouch for this.
            read = {_key(r) for r in items(source, "verified")}
            reviews = [
                r
                for r in reviews
                if _key(r) in read or not current_verifications([r], generated)
            ]
    fields["generated"], fields["verified"] = generated, reviews

    written = old_fields.get("generated") or {}
    origin = {k: written[k] for k in ("by", "at") if written.get(k)}
    pending = merged_items(KYO_CONFLICTS_KEY)
    pending += [{**c, **({"written": origin} if origin else {})} for c in conflicts]
    fields[KYO_CONFLICTS_KEY] = pending

    links = _merge_list(base.links if base else [], new.links, old.links)
    fields = {k: v for k, v in fields.items() if not blank(v)}
    concept = OKFConcept.from_frontmatter(fields)
    return _Note(ours.path, b"", concept, body, links), bool(conflicts)


# --- The whole bundle ----------------------------------------------------------


_FORBIDDEN = re.compile(r'[<>:"|?*\\\x00-\x1f]')
_DEVICE_NAME = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.IGNORECASE)


def _portable(name: str) -> str:
    """`name` as every system can store it. Windows refuses some characters,
    device names and trailing dots or spaces, and macOS takes two spellings
    of one accented letter for the same name."""
    parts = []
    for part in unicodedata.normalize("NFC", name).split("/"):
        part = _FORBIDDEN.sub("-", part).rstrip(". ") or "unnamed"
        parts.append(f"_{part}" if _DEVICE_NAME.match(part) else part)
    return "/".join(parts)


def _with_suffix(name: str, suffix: str, taken: Set[str]) -> str:
    stem, extension = posixpath.splitext(name)
    candidate, n = f"{stem}-{suffix}{extension}", 2
    while candidate.casefold() in taken:
        candidate, n = f"{stem}-{suffix}-{n}{extension}", n + 1
    return candidate


def _final_paths(
    wanted: Dict[str, str], base: _Side, renamed: Dict[str, str]
) -> Dict[str, str]:
    """A path of its own for every concept. Two that differ only in letter
    case are one file on Windows and macOS. A concept that was there before
    keeps its path, then the lowest id does."""

    def claim(node_id: str) -> Tuple[bool, str]:
        before = base.notes.get(node_id)
        return before is None or before.path != wanted[node_id], node_id

    asked, wanted = wanted, {i: _portable(path) for i, path in wanted.items()}
    taken: Set[str] = set()
    out: Dict[str, str] = {}
    everyone = {path.casefold() for path in wanted.values()}
    for node_id in sorted(wanted, key=claim):
        path = wanted[node_id]
        if path.casefold() in taken:
            suffix = slugify(node_id)[-12:]
            path = _with_suffix(
                f"{path}.md", suffix, {f"{p}.md" for p in taken | everyone}
            )
            path = path[: -len(".md")]
        if path != asked[node_id]:
            renamed[f"{asked[node_id]}.md"] = f"{path}.md"
        taken.add(path.casefold())
        out[node_id] = path
    return out


def _relocator(
    side: _Side, base: _Side, final: Dict[str, str]
) -> Callable[[str], _Note]:
    """Gives one side's concepts as they read once every concept is at its
    final path: moved, with their links rewritten. A link to where a concept
    was in `base` counts too: a file moved by hand leaves those behind."""
    moves = {
        n.path: final.get(i, n.path)
        for notes in (base.notes, side.notes)
        for i, n in notes.items()
    }
    if all(old == new for old, new in moves.items()):
        return side.notes.__getitem__
    paths = set(final.values())

    def remap(path: str) -> str:
        return moves.get(path, path)

    def relocate(node_id: str) -> _Note:
        note = side.notes[node_id]
        to = remap(note.path)
        row = note.concept.model_dump(mode="python")
        fields = moved_path_fields(
            row,
            note.path,
            to,
            remap,
            moves.__contains__,
            paths.__contains__,
            side.root_fallback,
        )
        body = rewrite_body_links(note.body, note.path, to, remap)
        links = [
            {**link, "target": rewrite_link(link["target"], note.path, to, remap)}
            for link in note.links
        ]
        if to != note.path and note.concept.id != node_id:
            row["id"] = node_id  # it came from the path, which is changing
        elif not fields and body == note.body and links == note.links:
            return dataclasses.replace(note, path=to)  # its bytes still hold
        concept = OKFConcept.model_validate({**row, **fields})
        reviews = carry_reviews(
            row.get("verified"),
            content_revision(note.concept, note.body),
            content_revision(concept, body),
        )
        concept = OKFConcept.model_validate({**row, **fields, "verified": reviews})
        return _Note(to, b"", concept, body, links)

    return relocate


def _same(a: _Note, b: _Note) -> bool:
    return a.data == b.data if a.data and b.data else a.state() == b.state()


def _edited(base: _Note, note: _Note, side: _Side) -> bool:
    """Whether a side changed a concept the other side deleted. A link that
    went because its target was deleted isn't an edit of this one."""
    if _same(base, note):
        return False
    paths = {n.path for n in side.notes.values()}
    links = [k for k in base.links if resolve_link(k["target"], base.path) in paths]
    was = dataclasses.replace(base, links=links)
    return note.path != base.path or was.state() != note.state()


def _merge_others(
    base: Files, ours: Files, theirs: Files, files: Files, renamed: Dict[str, str]
) -> None:
    """Files that aren't readable concepts. A text file merges by line if it
    can; otherwise both versions stay, one under another name."""
    # A folder's name is taken too: a file can't share it.
    taken = {
        "/".join(parts[: n + 1])
        for parts in (name.casefold().split("/") for name in files)
        for n in range(len(parts))
    }

    def put(name: str, data: bytes) -> None:
        to = _portable(name)
        if to.casefold() in taken:
            to = _with_suffix(to, hashlib.sha256(data).hexdigest()[:8], taken)
        if to != name:
            renamed[name] = to
        taken.add(to.casefold())
        files[to] = data

    for name in sorted({*base, *ours, *theirs}):
        was, a, b = base.get(name), ours.get(name), theirs.get(name)
        if a == b or b == was:
            chosen = a
        elif a == was:
            chosen = b
        elif a is None or b is None:
            chosen = a if b is None else b
        else:
            first, second = max(a, b), min(a, b)
            try:
                conflicts: List[Conflict] = []
                text = _merge_body(
                    None if was is None else was.decode("utf-8"),
                    first.decode("utf-8"),
                    second.decode("utf-8"),
                    conflicts,
                )
            except UnicodeDecodeError:
                text, conflicts = "", [{}]
            if conflicts or not name.endswith((".md", ".txt")):
                put(name, first)
                put(name, second)
                continue
            chosen = text.encode("utf-8")
        if chosen is not None:
            put(name, chosen)


def merge_bundles(
    base: Files,
    ours: Files,
    theirs: Files,
    now: Optional[datetime.datetime] = None,
) -> MergeResult:
    """Merge `ours` and `theirs`, which both started from `base` (empty if
    they never shared a version). Paths are relative to the bundle, with
    forward slashes; hidden files should be left out."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    was = _read(base)
    a, b = _read(ours, was), _read(theirs, was)
    renamed: Dict[str, str] = {}
    restored: List[str] = []
    wanted: Dict[str, str] = {}
    for node_id in sorted({*a.notes, *b.notes}):
        before = was.notes.get(node_id)
        mine, other = a.notes.get(node_id), b.notes.get(node_id)
        if mine and other:
            if before and mine.path == before.path:
                wanted[node_id] = other.path
            elif before and other.path == before.path:
                wanted[node_id] = mine.path
            else:
                wanted[node_id] = max(mine, other, key=_age).path
            continue
        only, side = (mine, a) if mine else (other, b)
        assert only is not None
        if before is not None:
            if not _edited(before, only, side):
                continue  # deleted on one side, untouched on the other
            restored.append(node_id)
        wanted[node_id] = only.path

    final = _final_paths(wanted, was, renamed)
    at_base, at_a, at_b = (_relocator(side, was, final) for side in (was, a, b))
    notes: Dict[str, _Note] = {}
    conflicted: List[str] = []
    for node_id in final:
        if node_id not in a.notes or node_id not in b.notes:
            note = at_a(node_id) if node_id in a.notes else at_b(node_id)
            if node_id in restored:
                entry = {"field": "file", "kept": "edited", "other": "deleted"}
                concept = note.concept.model_copy(deep=True)
                pending = concept.metadata.get(KYO_CONFLICTS_KEY)
                pending = pending if isinstance(pending, list) else []
                if entry not in pending:
                    concept.metadata[KYO_CONFLICTS_KEY] = [*pending, entry]
                note = dataclasses.replace(note, data=b"", concept=concept)
                conflicted.append(node_id)
            notes[node_id] = note
            continue
        mine, other = at_a(node_id), at_b(node_id)
        before = at_base(node_id) if node_id in was.notes else None
        if _same(a.notes[node_id], b.notes[node_id]):
            notes[node_id] = max(mine, other, key=_age)
        elif before and _same(was.notes[node_id], b.notes[node_id]):
            notes[node_id] = mine
        elif before and _same(was.notes[node_id], a.notes[node_id]):
            notes[node_id] = other
        elif before and other.state() == before.state():
            notes[node_id] = mine
        elif before and mine.state() == before.state():
            notes[node_id] = other
        else:
            notes[node_id], clash = _merge_note(before, mine, other, now)
            if clash:
                conflicted.append(node_id)

    titles = {note.path: note.concept.title or "" for note in notes.values()}
    files: Files = {}
    for note in notes.values():
        data = note.data
        if not data:
            text = render_concept(
                note.concept, note.body, note.links, note.path, titles
            )
            data = text.encode("utf-8")
        files[f"{note.path}.md"] = data
    _merge_others(was.others, a.others, b.others, files, renamed)
    return MergeResult(files, sorted(conflicted), restored, renamed)


__all__ = ["Files", "MergeResult", "concept_ids", "merge_bundles"]
