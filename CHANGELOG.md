# Changelog

## 0.3.19 (2026-12-28)

### Changed

- Search and link answers, and the notes listed at session start, name a note
  by its path (`decision/use-postgres`) instead of its `kyo-` id. Every tool
  and `kyo-cli` command that takes a note accepts either. A client that shows
  tool calls now shows which note an agent opened. A script that reads
  `kyo-` ids out of these answers needs changing; `kyo-cli` JSON still has
  `id`.
- `search_knowledge` lists partial matches that score under half of the best
  match by ID and title only, so an answer takes fewer tokens. `explain` still
  shows them in full, and `search_concepts` marks them `weak_match`.

## 0.3.18 (2026-12-27)

### Fixed

- `validate_bundle` stopped at a file that isn't valid UTF-8, without naming
  it. It now reports the file as an error (`K001`) and checks the rest.
- `validate_bundle` and exports warned (`W103`) about a reviewer or author
  whose name has a space, such as `human:Ada Lovelace`, which the
  specification allows. `--strict` failed because of it.
- `lint` lists a root `index.md` that isn't valid UTF-8 as `unreadable`.
- `upgrade_bundle --write` replaced a root `index.md` it couldn't read (not
  valid UTF-8, or broken YAML) with one holding only `okf_version`. It now
  stops with an error that names the file, and changes nothing.

## 0.3.17 (2026-12-26)

### Added

- `create_kyo_node` takes `links`, and `create_concept` takes `--link`, so a
  new note is linked in the same write. If a target doesn't exist, nothing is
  created.
- Creating a note names up to three close existing ones that it isn't linked
  to, so an agent can link them or update one instead.
- `lint` reports current notes whose titles differ only in punctuation or
  case, as `similar_titles`.
- `kyo-mcp --tools core` offers only the seven tools agents use most, about
  40% of the text a client loads. The default is still every tool.
- `kyo-cli sync refuse --reason TEXT` makes `sync setup` and `sync join` fail
  on a device whose notes another tool syncs. `sync allow` undoes it, and
  `doctor` shows it.
- Kyo notices when a newer version has used the same catalogue. An older
  server says so once, in a search result, `sync run` logs it and passes it to
  `--on-problem`, and `doctor` reports it. `stats` shows the version. Nothing
  is looked up online.

### Changed

- Tools that take `node_id` also accept `id`.
- `doctor` and the diff in `review` say how to start a history on a device
  that has none, and what doesn't work without one.
- Search results and project briefings show a trust tier only when there is a
  current review. No tier means unverified.
- The review queue puts notes shown in every project (tagged `global`, or of
  type `user`) right after those changed since their last review.

### Fixed

- `kyo-cli sync run` could hang when told to stop, until the service manager
  killed it, if two stop signals arrived together.

## 0.3.16 (2026-12-25)

### Added

- `kyo-cli history log --since DATE --tag TAG` lists what changed, one entry
  for each concept, with renames, moves, retirements and deletions.

### Changed

- Moving a concept that many others link to is faster. An edit made while the
  move is being worked out now stops it with nothing changed.

### Fixed

- The SessionStart hook took a folder with an empty `.git` in it for a
  project's root, and showed the wrong project's concepts.

## 0.3.15 (2026-12-25)

### Added

- `kyo-cli briefing PROJECT` and `get_project_briefing` give an agent the
  current guidance for a project tag, within a character budget and with a
  count of what was left out.
- `kyo-cli impact ID` and `get_dependency_impact` list the current concepts
  that depend on one, with the path that connects them.
- `d` in `kyo-cli review` shows what changed since the last human review, when
  the local history has the reviewed text.
- `kyo-cli search_concepts --explain` and `explain` in `search_knowledge` say
  why each result matched, and which retired concept it replaces.
- `kyo-cli edit ID` opens a concept's file in `$VISUAL` or `$EDITOR` and
  indexes it when the editor closes.
- `--content-file PATH` in `kyo-cli create_concept` and `update_concept` reads
  the body from a file, or from stdin with `-`.
- `--projects-dir` for `import_claude_memory` and `hook session-start`, and
  `KYO_PROJECTS_DIR`, name the folders projects live in.

### Changed

- A project's tag is its folder's path below the projects folder, so
  `~/Projects/acme/web-app` is `acme-web-app`, not `web-app`. The SessionStart
  hook also lists concepts tagged with an enclosing folder (`acme`) and, after
  them, with the bare folder name. Tags already in the catalogue stay as they
  are.
- The SessionStart hook always tells the agent which tag to use for the project,
  and to tag what holds everywhere `global`.
- The PyPI page ends with the release's notes.

## 0.3.14 (2026-12-25)

### Added

- `kyo-cli sync now --preview` and `sync join URL --preview` show what a sync
  would change, without changing anything. `--apply TOKEN` goes ahead only if
  nothing has changed since.
- `kyo-cli conflicts` lists what a sync merge left to settle in a concept, with
  both versions, and settles one entry at a time.
- `kyo-cli history show` and `history restore` recover one concept from an
  earlier commit, by its id, also after a move or a deletion.
- `kyo-cli doctor` checks the paths in use and the state of sync, offline and
  without writing.
- `expected_revision` in `update_kyo_node` (`--expected-revision` in the CLI)
  refuses an edit if the file changed since it was read.
- `kyo-cli get_concept --section` reads parts of a concept. `update_concept`
  takes `--old-text` and `--new-text`, `--add-tag` and `--remove-tag`.

### Changed

- A human review is bound to the text the reviewer saw, so any later edit to
  it retires the review, whatever its date. Moving a concept, which only
  rewrites links, keeps it. Older reviews still go by their dates.
- An interrupted move is finished by the next refresh. If a file was edited in
  between, Kyo stops instead of overwriting it.
- Kyo refuses to update, move or delete a concept whose file has an edit that
  isn't indexed, such as a half-finished one.
- `import_claude_memory --update` lists such concepts in `skipped` and imports
  the rest.

### Fixed

- A new file at a path another concept had used could replace that concept,
  and a write while a file didn't parse could lose the edit in it.
- Changing only a concept's tags or type didn't reach Mnemosyne.

## 0.3.13 (2026-12-23)

### Changed

- The history says what changed in commits of edits Kyo found in the files,
  such as `15 files: 8 updated, 7 retired` with a list, instead of "Edits made
  outside Kyo". Where another tool carries the notes between devices, every
  commit had that message.
- Search lists deprecated concepts after the others that match as well.

### Fixed

- The history ignores file modes. A sync tool that drops the executable flag
  made unchanged notes look edited.

## 0.3.12 (2026-12-23)

### Added

- `get_kyo_node` takes `sections`, to read only the parts of a large concept
  under those headings. `search_knowledge` shows the size of a large concept
  and the sections that matched.
- `update_kyo_node` takes `old_text` and `new_text`, to change part of a body
  without sending, or having read, the rest.

### Fixed

- Search hid better results behind one weak match: concepts matching only
  some of the words were looked for only when none matched them all. A short
  list is now filled up to five with them, marked as partial matches.
- Search found nothing when `verified_only`, `trust_tier`, `stale_only` or
  `current_only` removed every concept matching all the words, even if others
  matched some of them.

## 0.3.11 (2026-12-22)

### Added

- `kyo-cli sync run` keeps syncing without an agent: it pushes a few seconds
  after the notes change, whichever tool changed them, and retries after a
  failure. `--pull-every 0` is for a remote only this device pushes to, and
  `--on-problem` names a program to call when syncing needs you.
- `kyo-cli sync setup` without a URL uses the remote already added to the
  history, also when the history was pushed there by hand.
- `kyo-cli history init` says how to have the history pushed.

### Fixed

- The history leaves out files Resilio Sync is still receiving (`*.!sync`).

## 0.3.10 (2026-12-22)

### Fixed

- `kyo-cli sync join` on a device that already had a copy of the notes, from
  another sync tool, brought back notes deleted since. It now tells an old
  copy from a new or edited note.
- The warning about notes dated in the future was lost when the sync ran in
  the background. `kyo-cli sync status` and the SessionStart hook show it.

## 0.3.9 (2026-12-22)

### Added

- Sync between devices through a private git remote you own:
  `kyo-cli sync setup | join | now | status | stop`. It runs in the
  background after writes and every five minutes. Copies are merged concept
  by concept, following moves, and both versions are kept when two devices
  changed the same thing. It stops for the user before spreading the loss of
  most of the catalogue or pushing a secret.
- `lint_catalogue` has a `conflicts` check for what a merge couldn't settle.
  `update_kyo_node` with `conflicts_settled` (`--conflicts-settled` in the
  CLI) clears it.

### Changed

- The history leaves out symbolic links and nested repositories, and records
  files byte for byte whatever a `.gitattributes` says.

## 0.3.8 (2026-12-22)

### Added

- The MCP server sends instructions, so every client learns how to use Kyo
  and keep it true, not only those with the skill or the SessionStart hook:
  search first, and correct or retire a concept found to be wrong in the
  same session.
- The SessionStart hook gives the same upkeep rule. When content may mislead
  (stale concepts, broken links, duplicates), it adds one line with the
  counts. `--no-maintenance` leaves that line out.
- `lint_catalogue` has a `duplicates` check: current concepts with the same
  title and description. The `curate_catalogue` prompt covers it too.
- An optional git history of the bundle, started with
  `kyo-cli history init`: every write action is one commit that names what
  was done, and edits made outside Kyo get commits of their own.
  `kyo-cli history log` lists them. The repository is kept beside the
  database, not in the bundle, so a sync tool never touches it.

### Fixed

- `lint_catalogue` no longer reports a source on the machine's own disk
  (`~/notes.md`, `/home/me/repo/README.md`) as a broken link. The
  specification's validator still warns about these (`W116`).

## 0.3.7 (2026-12-12)

### Added

- `get_neighborhood` (MCP tool) and `kyo-cli neighborhood`: the nodes
  within `depth` links of a node (1 to 4, default 2), nearest first, each
  with the link it was reached by. It explores the cluster around a node
  without knowing the other end, which `find_path` needs.
- `move_kyo_node` (MCP tool) and `kyo-cli move_concept`: move a concept's
  file, by default to the `<type>/<title>` path a retitled or retyped
  concept would get if it were new. Every inline link, `x-kyo-links` entry
  and path field that reached the old path is rewritten to reach the new
  one, in the same absolute or relative form, and the moved file's own
  relative links follow it. `update_kyo_node` says when a new title or
  type no longer matches the file's path.
- MCP resources: `kyo://node/{node_id}` (a node's concept file),
  `kyo://lint` (the curation report) and `kyo://stats` (the catalogue
  overview), so a client can attach them without a tool call.
- MCP prompts: `curate_catalogue` works through what an agent can fix
  (broken links, stale content, orphans, missing descriptions), and
  `project_briefing` briefs on a project from the nodes tagged with it.
- A review path: the `review_queue` prompt and `kyo-cli review` take a
  person through the concepts waiting for their review. Concepts changed
  since their last review come first, then the kinds that steer agents
  (feedback, conventions, decisions, user notes), then the most linked-to.
  The prompt has the agent check each concept and record a review only
  when the person confirms it (`verify_kyo_node` asks them). The CLI asks
  at the terminal, or prints the queue with `--list`.

### Changed

- A concept retained in Hindsight now carries a `context` (its type and
  title), which steers fact extraction, and a `timestamp` from
  `generated.at` when that is a valid timestamp. A fact's date is now when
  the knowledge was written, not when it was synced. Neither is part of the sync hash, so existing
  nodes pick them up at their next content change rather than all
  resyncing at once.
- On Windows, the store's lock now holds across processes too (an
  `msvcrt` byte lock), so the MCP server and the CLI can't write at once.
  It used to lock only within one process.
- A concept file saved with Windows line endings (CRLF) is indexed with
  LF, so search text and link handling no longer see stray `\r`s. The file
  itself is left as it is.
- On Windows, Claude Code memory import finds the project folder behind a
  `C--Users-...` slug, so the project's name and tag come from the real
  folder name rather than the slug's last segment.

### Development

- CI type-checks the package and the CLI with pyright
  (`uv run pyright`), and runs the tests on macOS and Windows as well as
  Linux.

## 0.3.6 (2026-12-12)

### Changed

- Every MCP tool now rejects arguments it doesn't declare, with an error
  that lists the valid ones, and its input schema says
  `additionalProperties: false`. A misnamed argument used to be dropped
  without a word, so the tool ran on its default and gave a plausible but
  wrong answer. A caller that sends extra arguments now gets an error.
- Before its first Hindsight request, Kyo checks that `GET /health` at
  `HINDSIGHT_API_BASE_URL` answers like Hindsight. If not, Hindsight calls
  fail with a message naming the URL, instead of errors like
  `400 - invalid request` from whatever service answered, and
  `sync_all_to_memory_systems` skips Hindsight and reports it once
  (`hindsight: "unreachable"` and `hindsight_error`) rather than failing
  every node.

### Fixed

- `search_knowledge` accepts `query` as another name for `search_term`.
  Agents often send `query`, which the server dropped without a word, so
  every search listed the newest concepts instead
  (`Found N result(s) for: ""`).

## 0.3.5 (2026-12-10)

### Added

- `update_kyo_node` now accepts `sources` and `ontology` (`[]` / `{}` clears
  them without invalidating current reviews), and `create_kyo_node` accepts
  `ontology`.
- `kyo-cli` parity commands: `update_concept`, `delete_link` (alias
  `unlink_concepts`), `get_links`, `find_path`, and `trust_status`, plus
  `--source`, `--status`, `--stale-after`, `--superseded-by`, and
  `--resource-uri` on `create_concept`.
- `kyo-cli import_claude_memory --update` updates already-imported concepts
  when their source memory files have changed.
- `kyo-cli hook session-start` now includes cross-project `global`-tagged
  and `user`-type concepts (opt out with `--no-global`), follows
  `superseded_by` for deprecated matches, and shows `[Stale]` and trust-tier
  badges.

### Changed

- `verify_kyo_node` now refreshes the bundle and checks that the node exists
  before prompting the user via elicitation, so missing nodes fail without
  prompting and externally added files show their real title.
- `kyo-cli sync_to_hindsight`, `sync_to_mnemosyne`, and
  `trigger_consolidation` now exit 1 with a JSON error on stderr on failure,
  matching the rest of the CLI.
- Write operations now index the written file directly and run a single
  refresh per MCP write instead of multiple full-bundle scans; link rebuilds
  run in a single SQLite transaction and scope in-place edits to changed
  concepts; read-only refreshes no longer rewrite `.bundle-root` when
  unchanged; metadata-only queries omit `body_text`.
- `export_bundle` now holds the store's cross-process lock while refreshing
  and copying files.
- Malformed `x-kyo-ontology` and `resource` frontmatter values are now
  tolerated per OKF §11.2 rather than rejecting the concept file.
- `claude_code.py` now parses frontmatter with `okf_schema.parse_frontmatter`
  for consistent UTF-8 BOM and CRLF handling.
- **Mnemosyne is now an optional extra (`kyo-mcp[mnemosyne]`).** Without it
  installed, `sync_to_mnemosyne` is not offered (and
  `sync_all_to_memory_systems` is omitted if Hindsight is also unset), and
  full syncs skip Mnemosyne cleanly. Mnemosyne sync now includes concept
  bodies and forgets retired (deprecated or unknown-status) concepts.
- `sync_all_concepts` now tracks per-node sync failures per coroutine
  (`stats["errors"]`) instead of overwriting a shared `last_error` across
  concurrent tasks, and reports failed node IDs cleanly.
- `trigger_reflection` now emits periodic MCP progress heartbeats while
  waiting on Hindsight so clients with idle timeouts see live progress.

## 0.3.4 (2026-12-10)

### Added

- `catalogue_stats` MCP tool and `kyo-cli stats`: report total concepts and
  links, counts by type, status, trust tier and freshness, and the most-used
  tags (backed by an indexed `concept_tags` table, index schema v9).
- Structured filters on `search_knowledge` and `kyo-cli search_concepts`:
  filter by exact `tags` (`--tag`), `status` (`--status`), `verified_only`
  (`--verified-only`), `trust_tier` (`--trust-tier`), `stale_only`
  (`--stale-only`), and `current_only` (`--current-only`).

### Changed

- `search_knowledge` now shows each match's `description` and, when the
  query matched in the body, a highlighted FTS5 match snippet.
- Full-text search ranks by weighted BM25 (`title > description > tags >
body_text`) instead of unweighted columns.
- `search_knowledge(current_only=True)` now respects the bundle's declared
  `okf_version` when resolving bare `superseded_by` paths (§6.2), matching
  `store.refresh` and `lint_catalogue`.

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
