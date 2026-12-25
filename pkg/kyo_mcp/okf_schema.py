"""
Core types for kyo-mcp, modelling the Open Knowledge Format (OKF) v0.3.

Section references (§) are to docs/SPEC.md, vendored from
open-knowledge-format/open-knowledge-format. A concept document is YAML
frontmatter plus a markdown body (§4). `OKFConcept.to_markdown` and
`OKFConcept.from_markdown` convert between the two, and round-trip
losslessly: parse(to_markdown(c)) == c.

Reading follows the consumer rules of §11.2: a value that is null, empty,
or of an unexpected shape never rejects a concept. Only a missing `type`
does, since without one a file is not a concept (§3.2).
"""

import datetime
import re
from typing import Any, Dict, List, Literal, Optional, Tuple

import yaml
from kyo_mcp.common import parse_instant
from kyo_mcp.ontology import OntologyAnnotation
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

# The statuses Kyo's tools write (§5.4). A file may carry any other value:
# it is kept as written, and is not current knowledge.
ConceptStatus = Literal["draft", "stable", "deprecated"]
STATUSES = ("draft", "stable", "deprecated")
# Current knowledge (§5.4): not deprecated, and a status Kyo knows.
CURRENT_STATUSES = ("draft", "stable")


def is_current_status(status: Optional[str]) -> bool:
    """Whether a node with this status is current knowledge (§5.4). An
    absent status is stable."""
    return (status or "stable") in CURRENT_STATUSES


# Kyo's own frontmatter keys. OKF's concept ID is the file's path in a
# bundle (§2), so Kyo's opaque node id, its typed links and its ontology
# annotations travel as producer extension keys, named `x-<producer>-<name>`
# as §4.1 asks. Kyo 0.2 wrote them without the prefix; those names are
# still read, and a file is moved to the new names when Kyo next writes it.
KYO_ID_KEY = "x-kyo-id"
KYO_ONTOLOGY_KEY = "x-kyo-ontology"
LEGACY_KEYS = {"kyo_id": KYO_ID_KEY, "ontology": KYO_ONTOLOGY_KEY}

_NAIVE_DATE_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?$")


def blank(value: Any) -> bool:
    """§11.2: null, an empty string, and an empty list mean an absent key."""
    return value is None or value == "" or value == [] or value == {}


def normalize_instant(value: Any) -> Any:
    """A timestamp as written, with one repair: a date-time without an
    offset, which §5 does not allow, is read as UTC and gets a `Z`. Both
    valid forms (a date-time with an offset, and a date) are kept exactly,
    so a conformant document round-trips byte for byte. Anything else is
    kept too: consumers must not reject a document over it (§11.2)."""
    if isinstance(value, (datetime.date, datetime.datetime)):
        value = value.isoformat()
    if not isinstance(value, str):
        return value
    text = value.strip()
    if _NAIVE_DATE_TIME.match(text):
        return f"{text}Z"
    return value


def _as_text(value: Any) -> Any:
    """A scalar that YAML read as a number, boolean or date, as text. The
    spec asks producers to quote such values (§4); a consumer reads them."""
    if isinstance(value, (bool, int, float, datetime.date)):
        return str(value).lower() if isinstance(value, bool) else str(value)
    return value


def _as_list(value: Any) -> List[Any]:
    """§11.2: one item stands for a list of one; blank means none."""
    if blank(value):
        return []
    return value if isinstance(value, list) else [value]


class GeneratedInfo(BaseModel):
    """§5.2 `generated`: how the current content was produced. `by` is
    required by the spec; a mapping without it is kept as written and
    ignored (§11.2)."""

    model_config = ConfigDict(extra="allow")

    by: Optional[str] = None  # an actor (§7), e.g. "kyo-mcp/0.3.0"
    at: Optional[str] = None  # the last meaningful change to the content

    @field_validator("by", "at", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        return _as_text(value)

    @field_validator("at")
    @classmethod
    def _normalize_at(cls, value: Any) -> Any:
        return normalize_instant(value)


class VerificationEntry(BaseModel):
    """§5.2 `verified`: one verification event. An event without both `by`
    and `at` is kept as written, and doesn't count (§5.2)."""

    model_config = ConfigDict(extra="allow")

    by: Optional[str] = None
    at: Optional[str] = None

    @field_validator("by", "at", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        return _as_text(value)

    @field_validator("at")
    @classmethod
    def _normalize_at(cls, value: Any) -> Any:
        return normalize_instant(value)


class ProvenanceSource(BaseModel):
    """§5.1 `sources`: a material a concept derives from, with its optional
    credibility signals. Unknown keys on an entry are kept (§4.1), and so
    is an entry without its required `resource`, which consumers ignore."""

    model_config = ConfigDict(extra="allow")

    id: Optional[str] = None
    resource: Optional[str] = None
    title: Optional[str] = None
    author: Optional[str] = None
    usage_count: Optional[Any] = None  # a count; kept as written if not one
    last_modified: Optional[str] = None

    @field_validator(
        "id", "resource", "title", "author", "last_modified", mode="before"
    )
    @classmethod
    def _text(cls, value: Any) -> Any:
        return _as_text(value)

    @field_validator("last_modified")
    @classmethod
    def _normalize_last_modified(cls, value: Any) -> Any:
        return normalize_instant(value)


TrustTier = Literal["Unverified", "Machine-Confirmed", "Human-Reviewed"]


def _event_field(event: Any, key: str) -> Any:
    if isinstance(event, BaseModel):
        return getattr(event, key, None)
    return event.get(key) if isinstance(event, dict) else None


def current_verifications(
    verified: Any, generated: Any = None, revision: Optional[str] = None
) -> List[Any]:
    """The verification events that count (§5.3): those with both `by` and
    `at`, made at or after `generated.at`. When there is no `generated.at`
    to compare with, every complete event is current."""
    generated_at = parse_instant(_event_field(generated, "at"))
    current = []
    for event in _as_list(verified):
        by, at = _event_field(event, "by"), parse_instant(_event_field(event, "at"))
        if blank(by) or at is None:
            continue
        reviewed = _event_field(event, "x-kyo-revision")
        if revision and reviewed and reviewed != revision:
            continue
        if generated_at is None or at >= generated_at:
            current.append(event)
    return current


def carry_reviews(verified: Any, before: Optional[str], after: str) -> Any:
    """`verified` for a concept whose links were rewritten by a move. What
    the reviewer read hasn't changed, so a review of the text as it was
    counts for the rewritten one. Reviews of any other text are kept as is."""
    if not before or before == after or not isinstance(verified, list):
        return verified
    return [
        (
            {**event, "x-kyo-revision": after}
            if isinstance(event, dict) and event.get("x-kyo-revision") == before
            else event
        )
        for event in verified
    ]


def trust_tier(
    verified: Any, generated: Any = None, revision: Optional[str] = None
) -> TrustTier:
    """The §5.3 trust tier, from current verification events only: one by a
    `human:` actor makes the concept human-reviewed, others make it
    machine-confirmed, and none leaves it unverified. A review made before
    the content last changed doesn't count, since the reviewer never read
    the new text. Accepts a bare mapping as a list of one (§5.2)."""
    current = current_verifications(verified, generated, revision)
    if any(str(_event_field(v, "by")).startswith("human:") for v in current):
        return "Human-Reviewed"
    return "Machine-Confirmed" if current else "Unverified"


class NotAConceptError(ValueError):
    """A markdown file without frontmatter, or without a `type`: not a
    concept (§3.2). Consumers skip it; the bundle stays conformant."""


class _OKFLoader(yaml.SafeLoader):
    """SafeLoader that leaves timestamps as strings. PyYAML would otherwise
    turn an unquoted `2026-06-30T14:00:00Z` into a datetime, which neither
    validates as a string field nor serialises back to what was written."""


_OKFLoader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}

# Frontmatter opens with `---` on the first line and closes with the next
# line that is exactly `---` (§4).
_FRONTMATTER = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(?P<yaml>.*?)^---[ \t]*(?:\r?\n|\Z)(?P<body>.*)\Z",
    re.DOTALL | re.MULTILINE,
)


class OKFConcept(BaseModel):
    """One OKF v0.3 concept (§4). Frontmatter keys outside the fields below
    are kept in `metadata` and written back out unchanged (§4.1)."""

    # Kyo's node id; carried in frontmatter as `x-kyo-id` (see KYO_ID_KEY).
    id: Optional[str] = None

    # Required (§4.1)
    type: str

    # Recommended (§4.1)
    title: Optional[str] = None
    description: Optional[str] = None
    resource: Optional[Dict[str, str]] = None  # {"uri": "..."}; a bare URI in OKF
    tags: List[str] = []

    # Lifecycle and trust (§5)
    status: str = "stable"  # usually a ConceptStatus; others are kept
    superseded_by: Optional[str] = None  # a path (§6.2) to the replacement
    stale_after: Optional[str] = None
    generated: Optional[GeneratedInfo] = None
    verified: Optional[List[VerificationEntry]] = None
    sources: List[ProvenanceSource] = []

    # Every other frontmatter key: producer extensions, §10 computation
    # fields, `usage_window`, and so on.
    metadata: Dict[str, Any] = {}

    # Ontology annotations (Kyo extension, `x-kyo-ontology`)
    ontology: Optional[OntologyAnnotation] = None

    # The concept's OKF Concept ID (§2): its file path in a bundle, relative
    # to the bundle root, without the `.md` suffix. Kyo storage only, never
    # frontmatter: inside a bundle the file's location *is* the id.
    bundle_path: Optional[str] = None

    @field_validator("resource", mode="before")
    @classmethod
    def _resource_from_uri(cls, value: Any) -> Any:
        # OKF writes `resource` as a bare URI string (§4.1).
        if blank(value):
            return None
        if isinstance(value, str):
            return {"uri": value}
        if isinstance(value, (bool, int, float, datetime.date)):
            return {"uri": str(_as_text(value))}
        if isinstance(value, dict):
            cleaned = {
                str(k): str(_as_text(v))
                for k, v in value.items()
                if not blank(v)
                and isinstance(v, (str, bool, int, float, datetime.date))
            }
            return cleaned or None
        # §11.2: an unexpected shape must not reject the concept.
        return None

    @field_validator("verified", mode="before")
    @classmethod
    def _verified_as_list(cls, value: Any) -> Any:
        # §5.2: consumers MUST treat a bare mapping as a one-element list.
        # An empty list is the same as absent (unverified, §5.3); the
        # database stores it as [], a document omits the key. An entry
        # that isn't a mapping carries no event, so it is dropped.
        entries = [v for v in _as_list(value) if isinstance(v, (dict, BaseModel))]
        return entries or None

    @field_validator("sources", mode="before")
    @classmethod
    def _sources_as_list(cls, value: Any) -> Any:
        # §11.2: one entry stands for a list of one. A bare string is
        # read as the entry's resource.
        entries = []
        for entry in _as_list(value):
            if isinstance(entry, str):
                entry = {"resource": entry}
            if isinstance(entry, (dict, BaseModel)):
                entries.append(entry)
        return entries

    @field_validator("generated", mode="before")
    @classmethod
    def _generated_mapping(cls, value: Any) -> Any:
        # §11.2: blank is absent. A value that isn't a mapping carries no
        # actor, so it is ignored.
        return value if isinstance(value, (dict, BaseModel)) and value else None

    @field_validator("tags", mode="before")
    @classmethod
    def _tags_as_list(cls, value: Any) -> Any:
        # §11.2: a scalar is one tag, never split at commas.
        return [str(_as_text(t)) for t in _as_list(value) if not blank(t)]

    @field_validator("title", "description", "type", mode="before")
    @classmethod
    def _scalar_text(cls, value: Any) -> Any:
        return _as_text(value)

    @field_validator("status", mode="before")
    @classmethod
    def _status_default(cls, value: Any) -> Any:
        # §5.4: absent status means stable. Any other value is kept.
        return "stable" if blank(value) else _as_text(value)

    @field_validator("superseded_by", "stale_after", mode="before")
    @classmethod
    def _blank_is_absent(cls, value: Any) -> Any:
        return None if blank(value) else _as_text(value)

    @field_validator("stale_after")
    @classmethod
    def _normalize_stale_after(cls, value: Any) -> Any:
        return normalize_instant(value)

    def to_frontmatter(self) -> Dict[str, Any]:
        """The concept's frontmatter as a dict, in OKF key order."""
        frontmatter: Dict[str, Any] = {"type": self.type}

        if self.title:
            frontmatter["title"] = self.title
        if self.description:
            frontmatter["description"] = self.description
        if self.resource and (self.resource.get("uri") or self.resource.get("url")):
            frontmatter["resource"] = self.resource.get("uri") or self.resource["url"]
        if self.tags:
            frontmatter["tags"] = list(self.tags)

        # Always written, even when "stable": absent and "stable" mean the
        # same (§5.4), and the database can't remember which one a source
        # file used, so writing it every time keeps output deterministic.
        frontmatter["status"] = self.status
        if self.superseded_by:
            frontmatter["superseded_by"] = self.superseded_by
        if self.stale_after:
            frontmatter["stale_after"] = self.stale_after
        if self.generated:
            frontmatter["generated"] = self.generated.model_dump(exclude_none=True)
        if self.verified:
            frontmatter["verified"] = [
                v.model_dump(exclude_none=True) for v in self.verified
            ]
        if self.sources:
            frontmatter["sources"] = [
                s.model_dump(exclude_none=True) for s in self.sources
            ]

        if self.id:
            frontmatter[KYO_ID_KEY] = self.id
        if self.ontology:
            frontmatter[KYO_ONTOLOGY_KEY] = self.ontology.model_dump(exclude_none=True)

        # Extensions are kept but must not shadow the keys above.
        for key, value in self.metadata.items():
            frontmatter.setdefault(key, value)
        return frontmatter

    def default_body(self) -> str:
        """The minimal body used when a concept has none of its own."""
        body = f"# {self.title or 'Untitled'}\n"
        if self.description:
            body += f"\n{self.description}\n"
        return body

    def to_markdown(self, body: str = "") -> str:
        """Serialize the concept as an OKF concept document (§4).

        `body` is the concept's markdown body. When empty, a minimal body is
        generated from the title and description instead.
        """
        return render_document(self.to_frontmatter(), body or self.default_body())

    @classmethod
    def from_frontmatter(cls, frontmatter: Dict[str, Any]) -> "OKFConcept":
        """Build a concept from parsed frontmatter, moving every key that
        isn't a modelled field into `metadata` (§4.1)."""
        if not isinstance(frontmatter, dict):
            raise ValueError("OKF frontmatter must be a YAML mapping")
        # bundle_path is storage-only (see the field), so a frontmatter key
        # of that name is an ordinary extension. Kyo's own keys are read
        # under their 0.2 names too; the x- name wins if a file has both.
        modelled = set(cls.model_fields) - {"id", "metadata", "bundle_path", "ontology"}
        data: Dict[str, Any] = {}
        extras: Dict[str, Any] = {}
        for key, value in frontmatter.items():
            name = LEGACY_KEYS.get(key, key)
            if name == KYO_ID_KEY:
                if key == KYO_ID_KEY or "id" not in data:
                    data["id"] = None if blank(value) else str(value)
            elif name == KYO_ONTOLOGY_KEY and isinstance(value, dict):
                if key == KYO_ONTOLOGY_KEY or "ontology" not in data:
                    try:
                        OntologyAnnotation.model_validate(value)
                    except ValidationError:
                        # §11.2 / §4.1: malformed extension stays in metadata
                        # so it round-trips unchanged without rejecting the file.
                        extras[key] = value
                    else:
                        data["ontology"] = value
            elif key in modelled:
                data[key] = value
            else:
                extras[key] = value
        if blank(data.get("type")):
            raise NotAConceptError("not a concept: the frontmatter has no type (§3.2)")
        data["metadata"] = extras
        return cls.model_validate(data)

    @classmethod
    def from_markdown(cls, text: str) -> Tuple["OKFConcept", str]:
        """Parse an OKF concept document into (concept, body).

        Raises ValueError when there is no frontmatter block, or no `type`,
        the one required key (§4.1): such a file is not a concept (§3.2).
        """
        if not _FRONTMATTER.match(text):
            raise NotAConceptError("not a concept: the file has no frontmatter (§3.2)")
        frontmatter, body = parse_frontmatter(text)
        return cls.from_frontmatter(frontmatter or {}), body


def render_document(frontmatter: Dict[str, Any], body: str) -> str:
    """Render frontmatter and a body as an OKF markdown document (§4)."""
    dumped = yaml.safe_dump(
        frontmatter, default_flow_style=False, sort_keys=False, allow_unicode=True
    )
    return f"---\n{dumped}---\n{body}"


def _join_surrogates(value: Any) -> Any:
    r"""Recombine UTF-16 surrogate pairs in loaded strings. JSON-style
    escapes such as "\ud83d\ude00" (how json.dumps writes an emoji) are
    common in machine-written YAML, and PyYAML decodes each half as a lone
    surrogate: a str that can't be encoded to UTF-8 or stored. A lone
    surrogate with no partner becomes U+FFFD."""
    if isinstance(value, str):
        if any("\ud800" <= ch <= "\udfff" for ch in value):
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return value
    if isinstance(value, list):
        return [_join_surrogates(v) for v in value]
    if isinstance(value, dict):
        return {_join_surrogates(k): _join_surrogates(v) for k, v in value.items()}
    return value


def parse_frontmatter(text: str) -> Tuple[Optional[Any], str]:
    """Split a document into (parsed frontmatter, body). Frontmatter is None
    when the document has no frontmatter block. Raises yaml.YAMLError when
    the block isn't valid YAML. The body's CRLF line endings (a file saved
    on Windows) become LF, so the index and link handling see one form."""
    match = _FRONTMATTER.match(text)
    if not match:
        return None, text
    loaded = yaml.load(match.group("yaml"), Loader=_OKFLoader)
    return _join_surrogates(loaded), match.group("body").replace("\r\n", "\n")
