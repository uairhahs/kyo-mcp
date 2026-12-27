# Kyo and the Open Knowledge Format

Kyo keeps its catalogue as an [Open Knowledge Format](SPEC.md) (OKF) v0.3
bundle: a directory of markdown files with YAML frontmatter. This page says
what Kyo does with each part of the specification, as a producer (when it
writes files) and as a consumer (when it reads them). Section numbers (§)
refer to [SPEC.md](SPEC.md).

The short version: the files are the source of truth, any OKF v0.3 bundle
can be imported, every bundle Kyo writes passes the specification's own
validator, and Kyo's additions travel as `x-kyo-*` extension keys that
other consumers ignore.

## The bundle (§3)

| Spec                                                                  | Kyo                                                                                                                                                                                                                        |
| --------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A concept is a `.md` file with a non-empty `type` (§3.2)              | Indexed. Its concept ID (§2) is its path without `.md`.                                                                                                                                                                    |
| A `.md` file without frontmatter or `type` is not a concept           | Skipped, and listed as `not_concepts` in the refresh report and by `lint_catalogue`. A file that was a concept and loses its `type` keeps its last indexed version instead, since that is most likely an edit in progress. |
| `index.md` and `log.md` are reserved (§3.1)                           | Never read as concepts.                                                                                                                                                                                                    |
| Assets: files that aren't `.md` (§3.2)                                | Copied by `import_okf_bundle` and `export_okf_bundle`, so attester code and `references/` copies (§6.3) travel with the concepts.                                                                                          |
| Dot-paths are not part of the bundle; don't follow symlinks out of it | Both skipped.                                                                                                                                                                                                              |

## Frontmatter (§4, §11.2)

Kyo reads frontmatter the way §11.2 asks a consumer to, so no optional
value can make a concept unreadable:

- A null value, an empty string or an empty list is an absent key.
- One item where a list is expected (`tags`, `sources`, `verified`) is a
  list of one. A scalar `tags` value is one tag, never split at commas.
- A `sources` entry without `resource`, or a `verified` event without `by`
  and `at`, is kept in the file and ignored.
- A value outside the vocabulary, such as `status: archived`, is kept as
  written. A number, boolean or date where text is expected is read as
  text.

Unknown keys are kept at every level and written back unchanged (§4.1).

**Kyo's own keys** follow the `x-<producer>-<name>` convention of §4.1:

| Key               | Holds                                                                                                                                                                                          |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `x-kyo-id`        | The node id, stable when the file moves. Without it, an id is derived from the path, so every device indexing the same bundle agrees on it.                                                    |
| `x-kyo-links`     | Typed links: a list of `{rel, target}`, where `target` is a bundle path.                                                                                                                       |
| `x-kyo-ontology`  | SKOS or Dublin Core annotations, exported as Turtle by `get_kyo_node`.                                                                                                                         |
| `x-kyo-conflicts` | What a merge between devices couldn't settle: a list of `{field, kept, other, written}`, where `written` is the `by` and `at` of the version that wasn't kept, if known. Removed once settled. |
| `x-kyo-revision`  | On a review in `verified`, not at the top level: a SHA-256 fingerprint of the text the reviewer saw.                                                                                           |

Kyo 0.2 wrote these as `kyo_id`, `kyo_links` and `ontology`. Those names
are still read, and a file moves to the new names when Kyo next writes it
(or all at once with `kyo-cli upgrade_bundle --write`).

## Trust, provenance and lifecycle (§5)

**Timestamps.** Both v0.3 forms are accepted and kept as written: a
date-time with an offset, and a date (the start of that day in UTC). A
date-time without an offset is not valid; Kyo reads it as UTC and adds the
`Z` when it next writes the file.

**Trust tiers (§5.3).** A review counts only if it is _current_: made at
or after `generated.at`. `get_node_trust_status` shows the current reviews
and, separately, any earlier ones ("verified before the last change"). When
the content changes, an earlier review no longer counts, because the
reviewer never read the new text.

Kyo's reviews also carry `x-kyo-revision`, a fingerprint of the type, title,
description and body. If it doesn't match the current text, Kyo doesn't count
the review, even if `generated.at` wasn't updated. Other consumers see only
the dates, so they may still count it. A review without a fingerprint is
judged by its date alone.

`update_kyo_node` refreshes `generated.at` only for a content change (the
title, description, type or body). A change to tags, status, resource,
`stale_after` or `superseded_by` keeps the review current. Linking,
unlinking and verifying don't touch `generated` at all.

**Reviews.** `verify_kyo_node` records a `human:<name>` event only after
the user confirms it in the client (MCP elicitation), so an agent can't
claim a human review. Clients without elicitation use
`kyo-cli verify_concept` at a terminal instead.

**Freshness (§5.5).** A node is stale once `now >= stale_after`. A
`stale_after` that doesn't parse is never fresh: Kyo reports it as stale,
and `lint_catalogue` lists it as malformed.

**Lifecycle (§5.4).** `status` is `draft`, `stable` (the default) or
`deprecated`; another value is kept and treated as not current. To retire a
node, set `status: deprecated` and `superseded_by` to the node that
replaces it (`update_kyo_node(node, status="deprecated",
superseded_by=<id>)`). `search_knowledge(current_only=True)` follows
`superseded_by` chains to the replacement, and leaves out deprecated nodes
with no replacement and unknown statuses. The status also travels to
Hindsight: a node that is not current is retained with a `Status:` line
and the tag `kyo:not-current`, and `recall_from_hindsight` leaves such
memories out unless called with `current_only=False`.

**Sources (§5.1).** Kept with their credibility signals. A source whose
`resource` names a concept in the bundle is a graph edge (below). Nodes
pulled from Hindsight cite the memory as `hindsight:<bank>/<memory-id>`.

## Links and paths (§6)

Body links (§6.1) and path fields (§6.2) resolve by the same rules: a value
with a URI scheme is external, one starting with `/` resolves from the
bundle root, and anything else from the file's directory. In a bundle that
declares `okf_version` 0.2 or earlier, or none, a bare path field that
doesn't resolve there is tried from the bundle root (the v0.2 rule).

The graph (§6.4) has an edge for each body link and for each path field
that names a concept. OKF's edges are untyped; Kyo names each one:

| Edge from                                                   | Relation        |
| ----------------------------------------------------------- | --------------- |
| A body link                                                 | `references`    |
| `superseded_by`                                             | `superseded_by` |
| `sources[].resource`                                        | `derives_from`  |
| `resource`, `computation`, `executor` / `attester.resource` | `references`    |
| An `x-kyo-links` entry                                      | its `rel`       |

So that plain OKF consumers see Kyo's typed links too, Kyo writes each one
that the body doesn't already make as an ordinary relative link, in a
generated section between `<!-- kyo:links -->` and `<!-- /kyo:links -->`.
Reading a file strips that section again. Broken links are kept (§6.1) and
counted; `lint_catalogue` lists them.

## Index and log files (§8, §9)

`export_okf_bundle` writes an `index.md` in every directory. The root one
declares `okf_version: "0.3"` and keeps the bundle metadata (§8.1: `title`,
`description`, `license`, extensions) of the store's own root `index.md`,
if it has one. Kyo writes no `log.md`: several devices share one bundle
through a sync tool, and every write appending to one file would make sync
conflicts.

## Attested Computations (§10)

Stored and round-tripped, and their path fields are graph edges. Kyo
doesn't run executors or attesters, so it never presents a value as
attested.

## Validation and curation

`validate_okf_bundle` (`kyo-cli validate_bundle`) runs the specification's
own validator, vendored unmodified in `pkg/kyo_mcp/vendor/`. Errors break
conformance (§11.1); warnings and info carry the validator's codes, such as
`W116` for a path field that resolves nowhere or `I204` for a review older
than the last change. Kyo corrects two of the validator's bugs around it: a
file that isn't UTF-8 is reported as `K001` and doesn't stop the run, and an
actor id may contain spaces (§7).

`lint_catalogue` (`kyo-cli lint`) asks a different question: not whether
the bundle follows the specification, but what in it needs a person's
attention. Its checks are broken links, unresolved `superseded_by`,
malformed or passed `stale_after`, outdated reviews, deprecated nodes with
no replacement, unknown statuses, duplicates, titles that differ only in punctuation, conflicts left by a merge, orphans, and nodes without a description,
sources, or a current review. Every check reports its total, even when the
list is cut at `limit`. A source on the machine's own disk (`~/...`, or
an absolute path such as `/home/...`) is not counted as a broken link,
though the validator warns about it (`W116`): §6.2 reads a leading `/` as
the bundle's root.

## Upgrading a v0.2 bundle (§13)

```bash
kyo-cli upgrade_bundle                 # a dry run on the catalogue's bundle
kyo-cli upgrade_bundle --write --title "My knowledge"
kyo-cli upgrade_bundle path/to/bundle  # any other bundle
```

It applies the steps of §13 that need no judgment: `okf_version: "0.3"`
on the root `index.md` (created if missing), a leading `/` on path fields
that resolve only through the v0.2 root fallback, no frontmatter on
`log.md`, scalar `tags` as a list, an offset on date-times without one, and
Kyo's keys under their `x-kyo-` names. It also repairs the placeholder
sources Kyo 0.2 wrote (`kyo-cli` and `hindsight`). It reports the concepts
whose trust tier v0.3 reads lower, and leaves adding `superseded_by` to you.

## Known limits

- **Kyo re-serializes a file it changes.** Keys and values are kept, but
  the YAML layout and key order become Kyo's, and an absent `status` is
  written as `stable`. §4 asks producers not to re-serialize unchanged
  values; files Kyo doesn't change are left exactly as written.
- **Concurrent edits** to one file from two devices are merged by Kyo's own
  sync, which leaves what it can't settle in `x-kyo-conflicts`. With another
  sync tool, they are left to that tool. A conflict copy is indexed as its own node, with a warning if it
  repeats an `x-kyo-id`.
- **Typed relationships** stay a Kyo extension: v0.3 defers them (§12.2).
