# Changelog

## Unreleased

### Changed

- **A project's tag is its path below the projects folder.** The
  SessionStart hook and `import_claude_memory` tag a project with its
  folder's path below `~/Projects` (or `KYO_PROJECTS_DIR`), so
  `~/Projects/acme/web-app` is `acme-web-app`, not `web-app`. A project
  directly in the projects folder keeps the tag it had, and the hook
  still lists concepts tagged with a nested project's bare folder name
  (`web-app`), after the path-tagged ones. A memory folder from another
  machine is read from the slug segment after `Projects`.
- The SessionStart hook lists, besides the project's own concepts, those
  tagged with an enclosing folder (`acme`), and in a section of their
  own the user's global preferences: concepts tagged `global`, then those
  of type `user`, up to 15. Its note tells Claude to tag what it records with the
  project's path tag, and preferences that hold everywhere `global`.
- The hook lists up to 40 concepts by default (was 12), at most 8 of them
  full-text matches; when it leaves some out it says so rather than
  calling them "more by search". Long descriptions are cut to 200
  characters.
- The PyPI page ends with the release's notes from this changelog, not
  only a link to it.

### Added

- `--projects-dir DIR` for `import_claude_memory` and `hook
session-start` names the folder projects live in for that run
  (repeatable), in place of `KYO_PROJECTS_DIR`; give both the same one. A
  memory folder from another machine is also matched against that
  folder's path.
- `hook session-start` refuses a negative `--limit`.

## 0.3.3 (2026-12-09)

### Changed

- **Hindsight is opt-in.** It is used only when `HINDSIGHT_API_BASE_URL`
  is set; it no longer defaults to `http://localhost:8888`. If you relied on
  that default, set the variable. Without Hindsight:
  - the MCP server doesn't offer the Hindsight tools (`sync_to_hindsight`,
    `check_hindsight_sync_status`, `recall_from_hindsight`,
    `materialize_from_hindsight`, `trigger_reflection`,
    `trigger_consolidation`), which could only fail;
  - `sync_all` syncs Mnemosyne and reports Hindsight as not configured,
    rather than failing on every node;
  - a CLI call to a Hindsight command says it isn't configured.
- **Deleting a node contacts Hindsight only if the node was synced there.**
  A node that never reached Hindsight is deleted even when Hindsight is
  off or unreachable; before, the delete failed and kept the node unless
  `local_only` was passed. A node that was synced while
  `HINDSIGHT_API_BASE_URL` is now unset is still refused, since its
  memories can't be removed. Tombstones now record whether the node
  reached Hindsight (index schema v8).
- The bundle-mismatch error says what to do: when the configured folder is
  missing or empty, it names the bundle's real place (an out-of-date
  `KYO_BUNDLE_DIR`); otherwise it suggests `kyo-cli move_bundle`. A refresh
  refused this way no longer creates an empty folder at the configured
  path.

### Added

- `kyo-cli move_bundle <new_dir>` moves the bundle to a new folder, or
  adopts one you already moved or copied there. The index and sync state
  are kept. A folder holding less than half of the catalogue's concept
  files is refused.
- `kyo-cli import_claude_memory` imports Claude Code's memory files
  (`~/.claude/projects/*/memory/`) as concepts of their memory type,
  tagged `claude-memory` and with the project's name, with `[[name]]`
  references as links. The files are only read. Running it again skips
  memories already imported, and identical copies of one memory (a memory
  folder shared between machines) are imported once.
- `kyo-cli hook session-start`, a Claude Code SessionStart hook. It adds a
  note on using Kyo and the current concepts about the session's project.
  With `--replace-memory`, the note tells Claude to keep its memory in Kyo
  instead of memory files. It never fails a session.

## 0.3.2 (2026-12-08)

### Added

- `sync_all --verify` (and `sync_all_to_memory_systems(verify=True)`) lists
  the Hindsight bank and reports documents that no node owns, as
  `hindsight_orphans` and `hindsight_orphan_ids`. They are left in place:
  a bank may hold memories Kyo didn't write. Such documents can't be reached
  by a resync, a status tag or a delete, so a retired fact in one is
  otherwise recalled indefinitely.

### Changed

- **Kyo is licensed under the Mozilla Public License 2.0.** The README
  said MIT, but the repository had no license file. Under MPL-2.0 you can
  use Kyo in any project, open or closed; changes to Kyo's own files are
  shared under the same license.
- Kyo is published to PyPI as `kyo-mcp`, so `uvx kyo-mcp` works.

## 0.3.1 (2026-12-07)

### Changed

- **Recall leaves out knowledge that is no longer current** (§5.4).
  `recall_from_hindsight` now returns only memories of current nodes, as
  `search_knowledge(current_only=True)` does locally. Pass
  `current_only=False` (`kyo-cli recall_from_hindsight --include-retired`)
  to include deprecated and unknown-status nodes, for example to ask what
  was believed before a node was superseded.
- A node whose status is not `stable` is retained in Hindsight with a
  `Status:` line (and `Superseded by:`), and a deprecated or unknown-status
  node's document is tagged `kyo:not-current`. So deprecating a node now
  resubmits it to Hindsight once. Stable nodes keep their content and are
  not resubmitted.
- `materialize_from_hindsight` doesn't copy Kyo's own `kyo:` tags onto the
  nodes it creates.

## 0.3.0 (2026-12-07)

Kyo now follows [OKF v0.3](docs/SPEC.md), published in its own repository,
[open-knowledge-format/open-knowledge-format](https://github.com/open-knowledge-format/open-knowledge-format).
[docs/OKF.md](docs/OKF.md) describes what Kyo does with each part of it.

### Upgrading

Kyo 0.3 reads catalogues written by 0.2 as they are. To bring one fully up
to v0.3 in one go, run a dry run, read the report, then write:

```bash
kyo-cli upgrade_bundle
kyo-cli upgrade_bundle --write --title "My knowledge"
```

Before upgrading, note the behaviour changes below that may affect you:

- **A review counts only if it is newer than the last change** (§5.3).
  A node reviewed by a person and edited afterwards is no longer
  `Human-Reviewed` until someone reviews it again. `update_kyo_node` now
  refreshes `generated.at` only when the content changes (title,
  description, type or body), so changing tags or status keeps a review.
- **An unparseable `stale_after` is stale** (§5.5), where it used to be
  fresh.
- **Frontmatter keys are renamed**: `kyo_id`, `kyo_links` and `ontology`
  are now `x-kyo-id`, `x-kyo-links` and `x-kyo-ontology` (§4.1). The old
  names are still read. A Kyo 0.2 process reading a file 0.3 has written
  derives that node's id from its path instead, so upgrade every device
  that shares a bundle together.
- **Path fields resolve from the file's directory** (§6.2). A bundle with
  no `okf_version`, or 0.2, still falls back to the bundle root;
  `upgrade_bundle` adds the leading `/` that keeps such a path working
  after the bundle declares 0.3.

### Added

- `superseded_by` (§5.4): set it with `create_kyo_node` or
  `update_kyo_node` to retire a node in favour of another.
  `search_knowledge(current_only=True)` follows it to the replacement and
  leaves out deprecated and unknown-status nodes.
- Path fields are graph edges (§6.4): `superseded_by`, `sources[].resource`
  (`derives_from`), `resource`, and the §10 resources, when they name a
  concept.
- `lint_catalogue` tool and `kyo-cli lint`: a curation report of broken
  links, stale and malformed `stale_after`, outdated reviews, deprecated
  nodes without a replacement, unknown statuses, orphans, and nodes without
  a description, sources or a current review.
- `kyo-cli upgrade_bundle`: the §13 migration from v0.2, as a dry run
  unless `--write`.
- Import and export carry assets (non-markdown files, §3.2), such as
  attester code and `references/` copies.
- Export keeps the bundle metadata (§8.1) of the store's root `index.md`.
- MCP tool annotations: every tool has a title and read-only, destructive,
  idempotent and open-world hints, so a client can tell a lookup from a
  change without going by the name.
- `search_knowledge` reports the total number of matches before `limit`.
- `kyo-cli validate_bundle --strict` exits 1 on warnings too.

### Changed

- Validation runs the specification's own validator (vendored from the OKF
  repository). Findings carry its codes (`E002`, `W116`, `I204`, ...) and
  line numbers, and come as `errors`, `warnings` and `info`.
- Reading follows the §11.2 consumer rules: blank values are absent, one
  item is a list of one, an entry missing a required key is kept and
  ignored, and an unknown `status` is kept. None of these rejects a
  concept any more.
- A markdown file without frontmatter or `type`, such as a README, is not
  a concept (§3.2): it is skipped and listed in `not_concepts`, not
  reported as an error.
- A date (`2026-06-30`) is a valid timestamp in v0.3 and is kept as
  written, where 0.2 rewrote it to midnight UTC.
- `kyo-cli create_concept` no longer adds a `kyo-cli` placeholder to
  `sources`; `generated.by` already names the producer. Nodes materialized
  from Hindsight cite the memory as `hindsight:<bank>/<memory-id>`.
- Symbolic links that lead out of the bundle are not read.
- The version is defined once, in `kyo_mcp/__init__.py`.

## 0.2.0 and earlier

See the git history.
