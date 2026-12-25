"""OKF v0.3 bundle conventions shared by the store and the bundle tools:
concept paths and ids, links and path fields, and Kyo's generated links
section.

Section references (§) are to docs/SPEC.md. A concept's OKF id is its file
path in the bundle minus `.md` (§2), concepts link with standard markdown
links (§6.1), path fields such as `superseded_by` resolve by the same rules
(§6.2), and `index.md` / `log.md` are reserved (§3.1).

OKF links are untyped (§6.1), so Kyo's typed links travel as an
`x-kyo-links` extension key (§4.1) and, so that plain OKF consumers still
see the edge, as an ordinary relative link in a generated section between
LINKS_START and LINKS_END. Reading a file strips that section again.
"""

import posixpath
import re
import unicodedata
import uuid
from pathlib import Path
from typing import (
    Any,
    Collection,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Tuple,
    TypeGuard,
)
from urllib.parse import quote, unquote

import yaml

OKF_VERSION = "0.3"
RESERVED_FILENAMES = frozenset({"index.md", "log.md"})  # §3.1
KYO_LINKS_KEY = "x-kyo-links"
# What a sync merge couldn't settle: [{field, kept, other, written}] (merge.py).
KYO_CONFLICTS_KEY = "x-kyo-conflicts"
LEGACY_LINKS_KEY = "kyo_links"  # Kyo 0.2's name; still read
DEFAULT_RELATION = "references"

# §6.4: a path field that resolves to a concept is a graph edge. OKF's
# edges are untyped; Kyo names each by the field it comes from.
PATH_FIELD_RELATIONS = {
    "superseded_by": "superseded_by",
    "sources": "derives_from",
    "resource": "references",
    "computation": "references",
    "executor": "references",
    "attester": "references",
}
LINKS_START = "<!-- kyo:links -->"
LINKS_END = "<!-- /kyo:links -->"

# Fixed namespace for path-derived ids. Never change it: every device must
# derive the same id from the same path.
_ID_NAMESPACE = uuid.UUID("6f6b662d-6b79-6f2d-6964-2d7061746821")

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
# Export appends "\n" + the block to a body ending in "\n"; removing exactly
# that restores the original body.
_LINKS_BLOCK = re.compile(
    r"\n" + re.escape(LINKS_START) + r"\n.*?\n" + re.escape(LINKS_END) + r"\n",
    re.DOTALL,
)
_FENCED_CODE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.DOTALL | re.MULTILINE)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_INLINE_CODE = re.compile(r"`[^`\n]*`")
# [text](href) or [text](href "title"), but not an image ![alt](src).
_MARKDOWN_LINK = re.compile(
    r"(?<!!)\[(?:[^\]\\\n]|\\.)*\]\(\s*<?([^)\s>]+)>?(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
)
_URL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
# A link or an image, for rewriting a moved file's references.
_LINK_OR_IMAGE = re.compile(
    r"(!?)\[(?:[^\]\\\n]|\\.)*\]\(\s*<?([^)\s>]+)>?(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
)


# --- Identity and paths ------------------------------------------------------


def path_derived_id(bundle_path: str) -> str:
    """The id of a concept file that carries no `x-kyo-id`: derived from its
    path, so every device indexing the same bundle agrees on it, and it
    survives edits. A file that moves without an `x-kyo-id` is a new concept,
    as in OKF itself, where the path is the identity (§2)."""
    return f"kyo-{uuid.uuid5(_ID_NAMESPACE, bundle_path).hex[:12]}"


def available_id(path: str, reserved: Collection[str]) -> str:
    candidate = path_derived_id(path)
    n = 0
    while candidate in reserved:
        n += 1
        candidate = path_derived_id(f"{path}\0{n}")
    return candidate


def is_valid_kyo_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(_ID_PATTERN.match(value))


def slugify(text: str) -> str:
    """A lowercase, filesystem-safe path segment ("" if nothing survives)."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80].strip("-")


def is_valid_bundle_path(path: Optional[str]) -> TypeGuard[str]:
    """A concept id (§2): relative, no `..`, no `.md`, not a reserved name,
    and no hidden segment (those are skipped when scanning)."""
    if not path or path.startswith("/") or path.endswith(".md"):
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        return False
    return f"{parts[-1]}.md".lower() not in RESERVED_FILENAMES


def suggested_path(
    concept_type: Optional[str], title: Optional[str], node_id: str
) -> str:
    """`<type>/<title>` as slugs, for a concept that has no path yet."""
    folder = slugify(concept_type or "") or "concepts"
    name = slugify(title or "") or slugify(node_id) or "concept"
    return f"{folder}/{name}"


def concept_files(root: Path) -> Iterable[Tuple[Path, str]]:
    """(file, concept path) for every markdown file that may be a concept
    (§3.2): skipping reserved files (§3.1), hidden files and directories
    (such as .git, or a sync tool's temporary files), non-markdown files,
    and symbolic links that lead out of the bundle."""
    resolved_root = root.resolve()
    for file in sorted(root.rglob("*.md")):
        rel = file.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if file.name.lower() in RESERVED_FILENAMES or not file.is_file():
            continue
        if file.is_symlink() and not file.resolve().is_relative_to(resolved_root):
            continue
        yield file, rel.with_suffix("").as_posix()


def declared_version(root: Path) -> Optional[str]:
    """The `okf_version` the bundle-root index.md declares (§8.1), if any."""
    index = root / "index.md"
    try:
        text = index.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return declared_version_in(text)


def declared_version_in(text: str) -> Optional[str]:
    """The `okf_version` in the text of a bundle-root index.md, if any."""
    match = re.match(
        r"\ufeff?---[ \t]*\r?\n(.*?)^---[ \t]*$", text, re.DOTALL | re.MULTILINE
    )
    if not match:
        return None
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return None
    version = meta.get("okf_version") if isinstance(meta, dict) else None
    return None if version is None else str(version)


def allows_root_fallback(version: Optional[str]) -> bool:
    """§6.2: a bundle that declares okf_version 0.2 or earlier, or none,
    may resolve a bare path field from the bundle root."""
    if version is None:
        return True
    try:
        return tuple(int(part) for part in version.split(".")) <= (0, 2)
    except ValueError:
        return False


# --- Links -------------------------------------------------------------------


def body_link_targets(body: str) -> List[str]:
    """Every markdown link target in a body, ignoring code."""
    text = _INLINE_CODE.sub("", _FENCED_CODE.sub("", body))
    return [m.group(1) for m in _MARKDOWN_LINK.finditer(text)]


def resolve_link(href: str, from_path: str) -> Optional[str]:
    """The concept path an in-bundle link points at (§6.1), or None for an
    external link, a non-concept target, or one that leaves the bundle."""
    href = unquote(href.split("#", 1)[0].split("?", 1)[0])
    if not href or _URL_SCHEME.match(href) or not href.endswith(".md"):
        return None
    if href.startswith("/"):
        target = posixpath.normpath(href.lstrip("/"))
    else:
        target = posixpath.normpath(posixpath.join(posixpath.dirname(from_path), href))
    if target.startswith("..") or target in (".", ""):
        return None
    return target[: -len(".md")]


# Top-level folders of a Unix file system that absolute source paths start with.
_HOST_ROOTS = frozenset(
    "Users Volumes etc home media mnt nix opt private root run srv tmp usr var".split()
)


def is_host_path(value: str, bundle_folders: Collection[str] = ()) -> bool:
    """Whether a path field names a file on the machine (`~/notes.md`,
    `/home/me/repo/README.md`) and not one in the bundle, where a leading
    `/` means the bundle's root (§6.2). A top-level folder the bundle
    really has wins. It goes by the path's form and never looks at the
    disk: devices that share a bundle must get the same answer."""
    if value.startswith("~/"):
        return True
    root = value[1:].split("/", 1)[0] if value.startswith("/") else ""
    return root in _HOST_ROOTS and root not in bundle_folders


def path_field_values(frontmatter: Dict[str, Any]) -> List[Tuple[str, str]]:
    """(field, value) for every path field in a concept's frontmatter
    (§6.2): `resource`, `sources[].resource`, `superseded_by`, and the
    §10 `computation`, `executor.resource` and `attester.resource`."""
    out: List[Tuple[str, str]] = []

    def add(field: str, value: Any) -> None:
        if isinstance(value, str) and value.strip():
            out.append((field, value.strip()))

    add("resource", frontmatter.get("resource"))
    add("superseded_by", frontmatter.get("superseded_by"))
    add("computation", frontmatter.get("computation"))
    sources = frontmatter.get("sources")
    for entry in sources if isinstance(sources, list) else [sources]:
        if isinstance(entry, dict):
            add("sources", entry.get("resource"))
    for key in ("executor", "attester"):
        value = frontmatter.get(key)
        if isinstance(value, dict):
            add(key, value.get("resource"))
    return out


def resolve_path_field(
    value: str, from_path: str, exists, root_fallback: bool
) -> Optional[str]:
    """The concept path a path field names (§6.2), or None. `exists` says
    whether a concept path is in the bundle. A bare value resolves from the
    file's directory; in a bundle that allows it, one that doesn't resolve
    there is tried from the bundle root (the v0.2 rule). A scope descriptor
    in `sources` (prose, with spaces) is not a path."""
    if any(ch.isspace() for ch in value):
        return None
    target = resolve_link(value, from_path)
    if target is not None and exists(target):
        return target
    if root_fallback and not value.startswith("/") and not _URL_SCHEME.match(value):
        rooted = resolve_link(f"/{value}", from_path)
        if rooted is not None and exists(rooted):
            return rooted
    return target


def relative_link(target_path: str, from_path: str) -> str:
    """A relative markdown link (§6.1) from one concept to another. The
    spec recommends the absolute `/...` form, but Google's reference
    viewer ignores absolute links (okf/src/reference_agent/viewer/
    generator.py, `_extract_links`), so the relative form reaches more
    consumers. Both resolve to the same concept."""
    start = posixpath.dirname(from_path) or "."
    href = posixpath.relpath(f"{target_path}.md", start)
    return href if href.startswith("../") else f"./{href}"


def link_label(text: str) -> str:
    return re.sub(r"([\[\]\\])", r"\\\1", " ".join(text.split()))


class Section(NamedTuple):
    """A heading and the text under it. `end` is where the next heading of
    the same or a higher level starts, so it takes in subsections;
    `own_end` is where the next heading of any level does."""

    heading: str
    start: int
    own_end: int
    end: int


def body_sections(body: str) -> Tuple[int, List[Section]]:
    """The length of a body's intro, and the sections after it. The intro is
    what comes before the first section, with the opening title: a leading
    `# Title` that is the only heading of its level holds the whole body, so
    it is not a section of it. Lines in fenced code are not headings."""
    found: List[Tuple[int, str, int]] = []  # level, heading, offset
    fence = ""
    offset = 0
    for line in body.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        mark = _FENCE.match(text)
        if fence:
            if (
                mark
                and mark[1][0] == fence[0]
                and len(mark[1]) >= len(fence)
                and not mark[2].strip()
            ):
                fence = ""
        elif mark and not (mark[1][0] == "`" and "`" in mark[2]):
            fence = mark[1]
        elif heading := _HEADING.match(text):
            found.append((len(heading[1]), heading[2].strip(), offset))
        offset += len(line)
    if found and found[0][0] == 1 and all(level > 1 for level, _, _ in found[1:]):
        found = found[1:]
    sections = []
    for i, (level, heading_text, start) in enumerate(found):
        later = found[i + 1 :]
        own_end = later[0][2] if later else len(body)
        end = next((at for lv, _, at in later if lv <= level), len(body))
        sections.append(Section(heading_text, start, own_end, end))
    return (sections[0].start if sections else len(body)), sections


def one_line(text: Optional[str]) -> str:
    return " ".join((text or "").split())


def strip_links_block(body: str) -> str:
    """Remove the links section Kyo generates."""
    return _LINKS_BLOCK.sub("", body)


def append_links_block(body: str, entries: List[str]) -> str:
    """Append Kyo's generated links section. A body without a trailing
    newline gets one, so strip_links_block can undo this exactly."""
    if not body.endswith("\n"):
        body += "\n"
    lines = "\n".join(entries)
    return f"{body}\n{LINKS_START}\n## Links\n\n{lines}\n{LINKS_END}\n"


# --- Moving a concept ----------------------------------------------------------


def _ref_suffix(href: str) -> Tuple[str, str]:
    """`href` split before its `#fragment` or `?query`, which a rewrite
    keeps."""
    cut = min(
        (i for i in (href.find("#"), href.find("?")) if i >= 0), default=len(href)
    )
    return href[:cut], href[cut:]


def _encoded(href: str) -> str:
    """A path written as a link target: a space or parenthesis in it would
    end the markdown link, and a space makes a path field read as prose."""
    return quote(href, safe="/.-_~!$&'*+,;=:@")


def _moved_ref(value: str, want: str, from_new: str, absolute: bool) -> str:
    """A reference to concept path `want` from `from_new`, in the same style
    as `value`: absolute (`/...`) or relative."""
    _, suffix = _ref_suffix(value)
    href = f"/{want}.md" if absolute else relative_link(want, from_new)
    return _encoded(href) + suffix


def _moved_file_ref(href: str, from_old: str, from_new: str) -> str:
    """A relative reference to something that isn't a concept (an image, a
    PDF), rewritten so it still reaches the same file once the file holding
    it moves from `from_old` to `from_new`. Absolute and external
    references, anchors, and ones that leave the bundle stay as they are."""
    if from_old == from_new or href.startswith(("/", "#")) or _URL_SCHEME.match(href):
        return href
    base, suffix = _ref_suffix(href)
    target = posixpath.normpath(
        posixpath.join(posixpath.dirname(from_old), unquote(base))
    )
    if target.startswith("..") or target in (".", ""):
        return href
    rel = posixpath.relpath(target, posixpath.dirname(from_new) or ".")
    return _encoded(rel if rel.startswith("../") else f"./{rel}") + suffix


def rewrite_link(href: str, from_old: str, from_new: str, remap) -> str:
    """An in-bundle markdown link (§6.1) or `x-kyo-links` target, rewritten
    for a move: the file holding it moved from `from_old` to `from_new`
    (the same path if it stayed), and `remap` gives each concept path's
    new path. Unchanged when it still reaches the same concept."""
    target = resolve_link(href, from_old)
    if target is None:
        return href
    want = remap(target)
    if resolve_link(href, from_new) == want:
        return href
    return _moved_ref(href, want, from_new, href.startswith("/"))


def rewrite_path_field(
    value: str,
    from_old: str,
    from_new: str,
    remap,
    exists_old,
    exists_new,
    fallback: bool,
) -> str:
    """A path field (§6.2) rewritten for a move, as rewrite_link does for a
    link. A bare value that resolved from the bundle root (the v0.2 rule)
    is written in the absolute form."""
    target = resolve_path_field(value, from_old, exists_old, fallback)
    if target is None:
        return value
    want = remap(target)
    if resolve_path_field(value, from_new, exists_new, fallback) == want:
        return value
    absolute = value.startswith("/") or (
        fallback
        and not value.startswith(".")
        and resolve_link(value, from_old) != target
    )
    return _moved_ref(value, want, from_new, absolute)


def rewrite_body_links(body: str, from_old: str, from_new: str, remap) -> str:
    """Every in-bundle markdown link in a body rewritten for a move (see
    rewrite_link), leaving code and everything else as it is. In the moved
    file itself, relative links and images that reach other files (not
    concepts) are rewritten too, so they still reach them."""
    code = [m.span() for m in _FENCED_CODE.finditer(body)]
    code += [m.span() for m in _INLINE_CODE.finditer(body)]
    out = body
    for m in reversed(list(_LINK_OR_IMAGE.finditer(body))):
        if any(a <= m.start() < b for a, b in code):
            continue
        href = m.group(2)
        if not m.group(1) and resolve_link(href, from_old) is not None:
            new = rewrite_link(href, from_old, from_new, remap)
        else:
            new = _moved_file_ref(href, from_old, from_new)
        if new != href:
            out = out[: m.start(2)] + new + out[m.end(2) :]
    return out


def select_sections(
    node_id: str, body: str, wanted: List[str]
) -> Tuple[str, List[str]]:
    intro_end, sections = body_sections(body)

    def key(heading: str) -> str:
        return " ".join(heading.lstrip("#").split()).casefold()

    keys = {key(w) for w in wanted}
    unknown = [w for w in wanted if key(w) not in {key(s.heading) for s in sections}]
    if unknown:
        have = "; ".join(s.heading for s in sections) or "none, so read it whole"
        raise ValueError(
            f"No section named {', '.join(unknown)} in {node_id}. Sections: {have}"
        )

    parts, left_out, shown_to = [body[:intro_end]], [], intro_end
    for s in sections:
        if s.start < shown_to:
            continue  # inside a section already shown
        if key(s.heading) in keys:
            parts.append(body[s.start : s.end])
            shown_to = s.end
        else:
            left_out.append(s.heading)

    return "".join(parts), left_out


def replace_once(node_id: str, body: str, old_text: str, new_text: str) -> str:
    # Overlapping occurrences count too, which str.count would miss.
    first = body.find(old_text)
    if first < 0:
        raise ValueError(
            f"old_text isn't in the body of {node_id}; copy it exactly from "
            "the current node. Nothing was changed."
        )
    if body.find(old_text, first + 1) >= 0:
        raise ValueError(
            f"old_text is in the body of {node_id} more than once; include more "
            "of the text around it. Nothing was changed."
        )
    return body[:first] + new_text + body[first + len(old_text) :]
