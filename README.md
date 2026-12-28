<!-- markdownlint-disable-file MD033 MD041 -->
<!-- Centred images and shields need inline HTML; the banner is the heading. -->

<p align="center">
  <img src="docs/assets/banner.svg" alt="Kyo: a knowledge graph for agents, kept as plain markdown files" width="100%">
</p>

<p align="center">
  <a href="docs/SPEC.md"><img alt="OKF v0.3" src="https://img.shields.io/badge/OKF-v0.3-8a6d3b?style=flat-square"></a>
  <a href="CHANGELOG.md"><img alt="Version 0.3.19" src="https://img.shields.io/badge/version-0.3.19-c9a24e?style=flat-square"></a>
  <a href="https://www.python.org"><img alt="Python 3.13+" src="https://img.shields.io/badge/python-3.13%2B-5e574d?style=flat-square&amp;logo=python&amp;logoColor=white"></a>
  <a href="#license"><img alt="License: MPL-2.0" src="https://img.shields.io/badge/license-MPL--2.0-8a6d3b?style=flat-square"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#tools">Tools</a> ·
  <a href="#command-line">CLI</a> ·
  <a href="docs/OKF.md">How Kyo implements OKF</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

Kyo (経) is an MCP server whose catalogue is a folder of
[Open Knowledge Format](docs/SPEC.md) (OKF) v0.3 files: markdown with YAML
frontmatter, one file per concept. Agents create, link, search and review
knowledge through MCP tools. You can read, edit, diff and sync the same
files with any editor, git or a sync tool. Kyo keeps a SQLite index of
them for full-text search and graph queries.

That is all Kyo needs: no database server, no embedding service, no other
process. It can stand in for an agent's own memory, such as
[Claude Code's](#claude-code). If you run [Hindsight](#hindsight), Kyo can
also sync to it for semantic recall, and to Mnemosyne for spaced
repetition.

## Contents

- [Why Kyo](#why-kyo)
- [Quick start](#quick-start)
- [Claude Code](#claude-code)
- [History](#history)
  - [Catch up after time away](#catch-up-after-time-away)
  - [Recover one note](#recover-one-note)
- [Sync between devices](#sync-between-devices)
  - [Preview changes and resolve conflicts](#preview-changes-and-resolve-conflicts)
  - [As an off-site copy](#as-an-off-site-copy)
- [A concept](#a-concept)
- [How it works](#how-it-works)
- [Tools](#tools)
  - [Resources and prompts](#resources-and-prompts)
- [Command line](#command-line)
- [OKF v0.3](#okf-v03)
  - [Upgrading from Kyo 0.2](#upgrading-from-kyo-02)
- [Configuration](#configuration)
- [Safety](#safety)
  - [Moving the bundle](#moving-the-bundle)
- [Hindsight](#hindsight)
- [Running as a service](#running-as-a-service)
- [Development](#development)
- [Credits](#credits)
- [License](#license)
- [Contributing](#contributing)

## Why Kyo

- **The files are the source of truth.** The index is derived from them
  and rebuilt from them. Edit a concept in your editor and the next tool
  call sees it. Nothing Kyo knows lives only in its database.
- **Trust you can check.** Every concept records who generated it and
  when. New Kyo reviews record which version of the text the reviewer
  saw. Editing that text retires the review, even within the same second.
  Only a person can add a human review: the tool asks
  them to confirm it in the client.
- **Knowledge that ages honestly.** Concepts carry a `stale_after` date and
  a lifecycle. Deprecated concepts point at their replacement, and searches
  for current knowledge follow that pointer.
- **A real graph.** Markdown links, typed links and path fields such as
  `superseded_by` are all edges, so you can walk them or find the path
  between two concepts.
- **Interoperable by default.** Any OKF bundle imports, and every bundle
  Kyo writes passes the specification's own validator, which Kyo ships and
  runs. The spec's sample bundles round-trip byte for byte.
- **Safe to share across devices.** Writes are locked across processes. A
  bundle that looks unmounted or half-synced is never taken for mass
  deletion, and an HTTP server won't bind off loopback without your say-so.

<p align="center">
  <img src="docs/assets/trust.svg" alt="A timeline: a concept is unverified when an agent creates it, human-reviewed once alice reviews it, still human-reviewed after its tags change, and unverified again after an agent rewrites it, with alice's review kept as history" width="100%">
</p>

## Quick start

Kyo is on [PyPI](https://pypi.org/project/kyo-mcp/). Run it with no
clone, pointing it at the folder that will hold your knowledge:

```bash
export KYO_BUNDLE_DIR=~/knowledge
uvx kyo-mcp
```

Or install it as a tool, which puts `kyo-mcp` and `kyo-cli` on your
`PATH`:

```bash
uv tool install kyo-mcp
```

To run the latest unreleased code from `main` instead, use
`uvx --from "git+https://github.com/uairhahs/kyo-mcp#subdirectory=pkg" kyo-mcp`.

Add it to an MCP client. In Claude Code:

```bash
claude mcp add kyo -e KYO_BUNDLE_DIR=$HOME/knowledge -- uvx kyo-mcp
```

Or in any client's JSON config:

```json
{
  "mcpServers": {
    "kyo": {
      "command": "uvx",
      "args": ["kyo-mcp"],
      "env": { "KYO_BUNDLE_DIR": "/home/you/knowledge" }
    }
  }
}
```

From a clone, with [uv](https://docs.astral.sh/uv/):

```bash
cd pkg
uv run kyo-mcp                                     # stdio
uv run kyo-mcp --transport streamable-http --port 8000
uv run kyo-cli search_concepts "release process"   # the same catalogue from a shell
```

An agent skill, [skills/kyo/SKILL.md](skills/kyo/SKILL.md), tells an agent
when to search Kyo, what is worth recording, and how to write a concept
well. Copy or link its folder into your client's skills directory, such as
`~/.claude/skills/kyo` for Claude Code.

Nothing else needs to be running. Both memory bridges are opt-in:
Hindsight is off until `HINDSIGHT_API_BASE_URL` is set (see
[Hindsight](#hindsight)), and Mnemosyne is an optional extra
(`uv tool install "kyo-mcp[mnemosyne]"` or
`uvx --with mnemosyne-memory kyo-mcp`). Tools for unconfigured or
uninstalled memory systems aren't offered.

## Claude Code

Kyo can sit alongside Claude Code's own memory (the files in
`~/.claude/projects/<project>/memory/`) or replace it. Two pieces help
with the switch.

**Import what Claude Code already remembers.** Each memory file becomes a
concept of its memory type (`user`, `feedback`, `project`, `reference`),
tagged `claude-memory` and with the project's tag (below), and its `[[name]]`
references become links. The memory files are only read, and running it
again imports only what is new:

```bash
kyo-cli import_claude_memory --dry-run      # every project's memory folder
kyo-cli import_claude_memory                # or name folders: ~/.claude/projects/<p>/memory
kyo-cli import_claude_memory --projects-dir ~/work   # projects not under ~/Projects
```

**Put Kyo in front of each session** with a SessionStart hook. It adds a
short note on how to use Kyo and lists the current concepts about the
project. A project's tag is its folder's path below the projects folder
(`~/Projects`, `KYO_PROJECTS_DIR` or `--projects-dir`), so
`~/Projects/acme/web-app` is `acme-web-app`. Concepts with that tag come
first, then those tagged with an enclosing folder (`acme`), those tagged
with the bare folder name (`web-app`) and search matches. With
`--replace-memory` the note also tells Claude to record memories in Kyo
instead of writing memory files. When some
concepts may mislead (stale, duplicated, broken links), one more line says
how many; `--no-maintenance` leaves it out. In
`~/.claude/settings.json`:

```json
{
  "env": { "KYO_BUNDLE_DIR": "/home/you/knowledge" },
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "kyo-cli hook session-start --replace-memory"
          }
        ]
      }
    ]
  }
}
```

The hook runs in Claude Code's environment, not the MCP server's, so it
needs `KYO_BUNDLE_DIR` there too, as above or in your shell profile. It
never fails a session: if Kyo can't answer, it adds nothing and logs why.

## History

Kyo can keep a git history of the catalogue, so any change can be looked at
or undone. It needs `git`, and is off until you start it, once per device:

```bash
kyo-cli history init
kyo-cli history log
```

From then on each write is one commit that names it, such as
`Update Postgres is the store (kyo-3f2a...)`, even when it changes several
files. Changes Kyo finds in the files (from an editor, a sync tool or another
device) are committed apart from it, when Kyo next sees them. Their message is
worked out from the files: `Retire Old plan (kyo-81c0...)` for one, or
`15 files: 8 updated, 7 retired` with a list.

The repository is `history.git`, beside the database (on Linux in
`~/.local/share/kyo/`). It is not inside the bundle on purpose: a sync tool
can corrupt a shared `.git`, or roll it back along with your notes. It is
an ordinary repository, so git does the rest:

```bash
alias kyogit='git --git-dir="$HOME/.local/share/kyo/history.git"'
kyogit show <commit>
kyogit revert <commit>   # undo one action
```

It is local to the device until you turn on sync, and it doesn't need sync.
If another tool, such as Syncthing, copies your notes between devices, run
`history init` on each device where you want a history. Each records its own,
from that day on, including the changes the other tool brings in.

Moves also work with history disabled. Before changing files Kyo records
the intended writes beside the index. After an interruption, the next
refresh finishes the move. If a file differs from both expected versions,
sync pauses. Save your edits separately before restoring the expected
version and running `kyo-cli refresh`. The temporary plan contains note
text, so keep it private.

### Catch up after time away

```bash
kyo-cli history log --since 2026-01-31 --tag acme
```

This lists each note that changed since then once, however many commits
touched it, latest first: `created`, `renamed`, `moved`, `retired`,
`reinstated`, `edited` or `deleted`, with its old title and path. `details`
means only its tags, links, sources or reviews changed. A tag also finds
notes that had it and were deleted or lost it. Without `--since`, it covers
the whole history. To read a deleted note, take the first of its `commits`
and add `^`: `kyo-cli history show ID --at COMMIT^`.

Changes go by the date they were committed. An edit made on another device,
or in an editor, may be committed later than it was written.

### Recover one note

Pick a commit from `kyo-cli history log`. Use the concept ID even if the
file has moved since that commit.

```bash
kyo-cli history show ID --at COMMIT
kyo-cli history restore ID --at COMMIT
kyo-cli history restore ID --at COMMIT --apply PREVIEW
```

The second command shows a body diff and returns a `preview` token for
the third. If the destination changes, preview again. An existing note
keeps its current path, metadata and typed links. A deleted note returns
with its historical metadata and links if its path is free. Restore writes
a new commit and leaves other notes alone. Use `show` to copy just a
paragraph or inspect the original frontmatter.

## Sync between devices

Kyo syncs through a git remote you own: a private repository on GitHub or
GitLab, your own Forgejo, or a bare repository over SSH. There is no Kyo
server or account, and git's own credentials are used. Make an **empty,
private** repository, then:

```bash
kyo-cli sync setup git@example.com:me/kyo.git --device laptop   # the first device
kyo-cli sync join git@example.com:me/kyo.git --device desktop   # each other device
kyo-cli sync status
```

The label is stored in every commit, so the remote's host sees it. After
that it is automatic: shortly after each write, and every five minutes while
an agent has Kyo open, or when you use `kyo-cli`. Offline, writes work as
usual and go out later. `KYO_SYNC_AUTO=0` leaves it to `kyo-cli sync now`.

If you already added a remote to the history yourself, `kyo-cli sync setup
--device laptop` without a URL uses that one.

If another tool already syncs a device's notes, stop anyone, an agent
included, from setting sync up there too:

```bash
kyo-cli sync refuse --reason "Resilio syncs these notes"
```

`sync setup` and `sync join` then fail with that reason, and `doctor` shows
it. `kyo-cli sync allow` undoes it.

### Preview changes and resolve conflicts

Use `kyo-cli sync now --preview` or `kyo-cli sync join URL --preview`.
Kyo fetches into temporary Git storage and reports changes on each side
by concept ID. It leaves the live bundle, index, history and remote alone.
To check that the inputs still match, pass the returned `preview` token
to `sync now --apply TOKEN` or `sync join URL --device LABEL --apply TOKEN`.
The usual safety checks still run on apply. A preview does not pause
automatic sync.

Run `kyo-cli conflicts ID` to see numbered entries, both values, available
provenance and body diffs. Leave a decision pending by taking no action.
To settle one entry, use its number and the revision from that listing.

```bash
kyo-cli conflicts ID 1 --take other --expected-revision REV
```

Use `--take kept` to accept the current note, or `--edit TEXT` to supply
new text for a passage or text field. List again after each change because
the numbers and revision change. For an ambiguous passage, custom field or
delete decision, edit the note manually and accept the result with
`--take kept`. Deleting the whole concept requires `delete_concept`.

### As an off-site copy

With one device in it, the remote is a backup with a history, and you don't
need to sync anything else through it. If Resilio, Syncthing or the like
already carries the notes between your devices, keep it, and set up the
remote on one that is always on. There, let Kyo run as a service, since no
agent keeps it open:

```bash
kyo-cli sync run --pull-every 0 --on-problem notify-me
```

It pushes a few seconds after the notes change, whichever tool changed them,
and otherwise does nothing. `--on-problem` names a program that is called
with a title and a message when syncing needs you.

- **Two devices changed one concept:** edits to different fields and
  passages are combined. If both changed the same one, the newer stays, the
  other is kept in the concept's `x-kyo-conflicts`, and `lint_catalogue`
  lists it until someone settles it.
- **It stops and asks** before spreading the loss of most of the catalogue,
  and before pushing what looks like a key or token. It refuses a remote
  that anyone can read, and never force-pushes.
- **The host can read your notes.** They aren't encrypted. Anyone who can
  write to the remote can change what your agents read, so give access to
  no one else.
- **Between two devices, use one sync tool.** If Syncthing or the like also
  carries the notes between devices that both sync here, it can replace one
  side of an edit before Kyo merges it, so the newest file wins as it would
  without Kyo.

## A concept

This is what Kyo writes when an agent creates a node, links it, and a
person reviews it. It is an ordinary OKF concept: any OKF consumer can read
it, and you can edit it by hand.

```markdown
---
type: Playbook
title: Rotate the signing key
description: Steps to rotate the release signing key without breaking verification.
tags:
  - security
  - release
status: stable
stale_after: "2027-06-01"
generated:
  by: kyo-mcp/0.3.19
  at: "2026-12-07T10:12:00Z"
verified:
  - by: human:alice
    at: "2026-12-07T15:40:00Z"
x-kyo-id: kyo-3f9a1c0e2b7d
x-kyo-links:
  - rel: depends_on
    target: /system/release-pipeline.md
---

# Rotate the signing key

1. Generate the new key on the offline machine.
2. ...

<!-- kyo:links -->

## Links

- depends_on: [Release pipeline](../system/release-pipeline.md)

<!-- /kyo:links -->
```

- The path, `playbook/rotate-the-signing-key.md`, is the concept's OKF id.
  `x-kyo-id` keeps Kyo's node id stable if you move the file.
- alice's review is newer than `generated.at`, so the trust tier is
  **Human-Reviewed**. If an agent rewrites the steps, it drops to
  Unverified until someone reviews it again.
- The typed link lives in `x-kyo-links`. The generated `Links` section
  repeats it as a plain markdown link, so tools that know nothing of Kyo
  still see the edge.

## How it works

<p align="center">
  <img src="docs/assets/how.svg" alt="Agents, through MCP tools, and kyo-cli write through Kyo, which writes the file and then indexes it. You read and edit the same files directly. The files are the source of truth; the SQLite index is rebuilt from them." width="100%">
</p>

Tools, and CLI commands that use the index, first refresh it from the files.
Only files whose size or modification time changed are re-read, and only those
whose content changed are re-indexed. Every write goes through the store,
which writes the file and then indexes it, holding a lock that several
server processes and the CLI share. Graph queries build a NetworkX view on
demand, so nothing is cached between calls.

## Tools

Every tool carries MCP annotations (a title, and read-only, destructive,
idempotent and open-world hints), so a client can tell a lookup from a
change without going by the name. Failures come back as MCP tool errors,
not as successful results containing error text.

Clients that load every tool pay for all their descriptions in each
session. Start the server with `--tools core` to offer only
`search_knowledge`, `get_kyo_node`, `create_kyo_node`, `update_kyo_node`,
`link_kyo_nodes`, `lint_catalogue` and `verify_kyo_node`. That is about half
of the text, or 40% if the memory system tools are on too. The prompts still
work, and `kyo-cli` still does the rest. Clients that fetch tool descriptions
on demand gain little from it.

**Naming a node**

Search and link answers name a node by its path in the bundle, such as
`decision/use-postgres`, so a client that shows tool calls shows what an
agent opened. Every tool and `kyo-cli` command that takes a node accepts its
path or its `kyo-` id. The path changes when the file moves; the id doesn't.

**Catalogue**

Use `get_project_briefing` or `kyo-cli briefing PROJECT` for an exact
project tag. The text budget defaults to 4,000 characters, including the
omitted count. Set `include_global` to include global guidance and user
preferences. The existing project briefing prompt also supports full-text
lookup when a tag has no matches.

| Tool                   | What it does                                                                                                                                                          |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `create_kyo_node`      | Create a node: type, title, description, tags, body, sources, `stale_after`, `superseded_by`, `ontology`, `links`                                                     |
| `get_kyo_node`         | The node's file as stored, only some `sections` of it, or Turtle RDF                                                                                                  |
| `update_kyo_node`      | Change fields (including `sources` and `ontology`); `""`/`[]`/`{}` clears. `old_text`/`new_text` changes part of the body. Content changes refresh `generated`        |
| `move_kyo_node`        | Move a node's file (by default to `<type>/<title>`) and rewrite every link and path field that pointed at it                                                          |
| `delete_kyo_node`      | Delete a node, its links and its synced memories                                                                                                                      |
| `search_knowledge`     | Ranked full-text search with descriptions, snippets, filters (`tags`, `status`, trust, stale) and `current_only`. Much weaker matches are listed by ID and title only |
| `get_project_briefing` | Current guidance for an exact project tag, within a character budget                                                                                                  |
| `catalogue_stats`      | Overview of the catalogue: concept and link counts, types, statuses, trust tiers, freshness and top tags                                                              |
| `refresh_okf_bundle`   | Re-read the files and report edits, removals, parse errors and non-concepts                                                                                           |

**Graph**

Use `get_dependency_impact` or `kyo-cli impact ID` to find current notes
that depend on a changed fact. Each result includes a shortest path back
to the source. By default the search follows incoming `depends_on` and
`derives_from` links up to three hops, including through retired notes.

| Tool                    | What it does                                                        |
| ----------------------- | ------------------------------------------------------------------- |
| `link_kyo_nodes`        | Add a typed, directed link                                          |
| `unlink_kyo_nodes`      | Remove links between two nodes                                      |
| `get_node_links`        | A node's incoming and outgoing links                                |
| `find_path`             | The shortest chain of links between two nodes                       |
| `get_neighborhood`      | The nodes within a few links of one node                            |
| `get_dependency_impact` | The current nodes that depend on one, with a shortest path for each |

**Trust and curation**

| Tool                    | What it does                                                                                                                          |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| `verify_kyo_node`       | Record a human review, once the user confirms it in the client (or run `kyo-cli verify_concept`)                                      |
| `get_node_trust_status` | Trust tier from current reviews, earlier reviews, freshness, lifecycle and sources                                                    |
| `lint_catalogue`        | What needs attention: sync conflicts, broken links, stale or unreviewed nodes, outdated reviews, duplicates, orphans, missing sources |

**Bundles**

| Tool                  | What it does                                                                |
| --------------------- | --------------------------------------------------------------------------- |
| `export_okf_bundle`   | Write a standalone OKF v0.3 copy, with an `index.md` per directory          |
| `import_okf_bundle`   | Copy any OKF bundle's concepts and assets into the catalogue, byte for byte |
| `validate_okf_bundle` | Run the specification's validator on a directory                            |

**Memory systems** (optional; Hindsight tools are offered only when
`HINDSIGHT_API_BASE_URL` is set, `sync_to_mnemosyne` only when
`kyo-mcp[mnemosyne]` is installed, and `sync_all_to_memory_systems` when at
least one is available)

| Tool                          | What it does                                                                  |
| ----------------------------- | ----------------------------------------------------------------------------- |
| `sync_to_hindsight`           | Queue a node (summary, tags and body) for Hindsight fact extraction           |
| `check_hindsight_sync_status` | Whether a queued extraction has finished                                      |
| `recall_from_hindsight`       | Semantic search across synced nodes, current knowledge only unless asked      |
| `materialize_from_hindsight`  | Turn recalled memories back into nodes                                        |
| `trigger_reflection`          | Ask Hindsight to reflect on a question                                        |
| `trigger_consolidation`       | Run Hindsight's consolidation                                                 |
| `sync_to_mnemosyne`           | Add a node to spaced repetition                                               |
| `sync_all_to_memory_systems`  | Sync every changed node, and remove the memories of nodes deleted outside Kyo |

### Resources and prompts

A client can attach these to a conversation without a tool call:

| Resource               | What it holds                                         |
| ---------------------- | ----------------------------------------------------- |
| `kyo://node/{node_id}` | A node's concept file and a summary of its links      |
| `kyo://lint`           | The curation report (`lint_catalogue`)                |
| `kyo://stats`          | Totals by type, status, trust and freshness, top tags |

And offers three prompts, ready-made tasks a person can pick:

| Prompt                       | What it asks for                                                                                           |
| ---------------------------- | ---------------------------------------------------------------------------------------------------------- |
| `curate_catalogue`           | Fix what an agent can: broken links, stale content, duplicates, orphans, missing descriptions              |
| `review_queue [count]`       | Take you through the concepts waiting for your review, checking each one; it records only what you confirm |
| `project_briefing <project>` | A briefing on a project from the nodes tagged with it (or matching it)                                     |

## Command line

During `kyo-cli review`, press `d` to compare the current type, title,
description and body with the last human review. Kyo follows the note
across moves in local history. If it cannot match the reviewed fingerprint,
it explains why and shows the complete current note. Pressing `d` leaves
the review pending. Notes changed since their last review come first, then
those shown in every project (tagged `global`, or of type `user`), then the
types that steer agents, such as decisions, then the most linked-to.

Run `kyo-cli doctor` to check which bundle, index and history paths are
active and whether sync needs attention. It works offline and skips
refresh and background sync. Read the JSON `ok` and `problems` fields
for the result. The output includes local paths, so check them before
sharing it. It also says when a newer Kyo has used the catalogue: a server
keeps the version it started with until you restart it. If the device keeps
no history, `history.next` says what that turns off and how to start one. It omits note contents, remote URLs and raw sync errors.

For concurrent editing, pass the revision from a Markdown or section read as
`expected_revision` to `update_kyo_node`. The CLI equivalent is the `revision`
from `get_concept` and `update_concept --expected-revision`. A changed file
causes a conflict. Read it again before retrying.

`search_concepts --explain` (`explain` in `search_knowledge`) says which
words matched in which fields, which weren't found, and, with
`--current-only`, which retired note a result replaces.

`kyo-cli edit ID` opens a note's own Markdown file in `$VISUAL`, or else
`$EDITOR`, and indexes it when the editor closes. If the result can't be
read, Kyo says why and leaves your text in the file. An editor that returns
at once needs its wait option, such as `EDITOR="code --wait"`.

`create_concept` and `update_concept` read a longer body from a file with
`--content-file PATH`, or from stdin with `--content-file -`. Empty input is
refused, so a failed command in a pipe can't wipe a note.

`kyo-cli` works on the same catalogue, prints JSON, and exits 1 with a JSON
error on failure. It starts fast enough to call from scripts and agent
harnesses.

```text
search_concepts <query> [--limit N] [--verified-only] [--type T] [--tag T]
                        [--status S] [--trust-tier T] [--stale-only] [--current-only]
                        [--explain]
stats [--tag-limit N]
doctor
briefing PROJECT [--budget CHARACTERS] [--include-global]
impact ID [--depth N] [--relation NAME ...] [--limit N]
conflicts <id> [N (--take kept|other | --edit TEXT) --expected-revision REV]
get_concept <id> [--section HEADING ...]
create_concept <title> <summary> [--content TEXT | --content-file PATH]
               [--type T] [--tag T] [--source S] [--status S] [--stale-after D] [--superseded-by ID]
               [--resource-uri URI] [--link ID[=RELATION]]
update_concept <id> [--expected-revision REV] [--title T] [--summary D]
               [--content TEXT | --content-file PATH] [--type T]
               [--old-text TEXT --new-text TEXT] [--add-tag T] [--remove-tag T]
               [--tag T | --clear-tags] [--status S] [--resource-uri URI]
               [--stale-after D] [--superseded-by ID] [--source S | --clear-sources]
               [--conflicts-settled]
edit <id>
create_link <source> <target> <relation>
delete_link <source> <target> [--relation REL]   (alias: unlink_concepts)
get_links <id> [--direction in|out|both]
find_path <source> <target> [--undirected]
neighborhood <id> [--depth N] [--direction in|out|both] [--limit N]
trust_status <id>
verify_concept <id> [--by NAME]
review [--limit N] [--by NAME] [--list]
move_concept <id> [--to PATH]
delete_concept <id> [--local-only]
refresh [--allow-mass-removal]
lint [--check NAME ...] [--limit N] [--strict]
export_bundle <dir> [--overwrite]
import_bundle <dir>
validate_bundle <dir> [--strict]
upgrade_bundle [dir] [--write] [--title T] [--description D]
move_bundle <new_dir>
history init | log [--limit N] [--since DATE] [--tag T]
history show <id> --at COMMIT
history restore <id> --at COMMIT [--apply PREVIEW]
sync setup [url] --device LABEL | join <url> --device LABEL
sync now [--preview | --apply TOKEN] [--allow-mass-removal] [--allow-secrets] | status | stop
sync refuse --reason TEXT | allow
sync run [--pull-every MINUTES] [--on-problem COMMAND]
import_claude_memory [memory_dir ...] [--project NAME] [--projects-dir DIR]
                     [--dry-run] [--update]
hook session-start [--replace-memory] [--limit N] [--no-global] [--no-maintenance]
                   [--projects-dir DIR]
sync_all [--verify]
sync_to_hindsight | sync_to_mnemosyne | check_hindsight_operation <id>
recall_from_hindsight <query> [--limit N] [--include-retired]
materialize_from_hindsight <query> [--limit N]
trigger_reflection [query] [--concept-id ID]
trigger_consolidation
```

## OKF v0.3

Kyo implements [OKF v0.3](docs/SPEC.md) as both producer and consumer.
[docs/OKF.md](docs/OKF.md) maps each part of the spec to what Kyo does. The
highlights:

- Concepts are `.md` files with a `type`. Other markdown files, such as a
  README, are skipped, and other files are assets that travel with the
  bundle.
- Odd values never make a concept unreadable: blank is absent, one item is
  a list of one, and unknown keys and values are kept (§11.2).
- Reviews must be dated at or after `generated.at` (§5.3). New human
  reviews also carry `x-kyo-revision`, a fingerprint of the type, title,
  description and body. Older reviews still rely on timestamps alone.
  When editing those files by hand, update `generated.at` too.
  An unparseable `stale_after` is stale (§5.5).
- `superseded_by` retires a concept in favour of another (§5.4).
- Links and path fields resolve the same way, and both are graph edges
  (§6).
- Kyo's own keys are `x-kyo-id`, `x-kyo-links`, `x-kyo-ontology` and, while
  a sync conflict is unsettled, `x-kyo-conflicts` (§4.1).

Kyo stores Attested Computations (§10) but doesn't run them, so it never
presents a value as attested. Typed relationships remain a Kyo extension,
since v0.3 defers them.

### Upgrading from Kyo 0.2

Kyo 0.3 reads 0.2 catalogues as they are. To move one fully to v0.3:

```bash
kyo-cli upgrade_bundle            # dry run: what would change, and trust tiers v0.3 reads lower
kyo-cli upgrade_bundle --write --title "My knowledge"
```

See the [changelog](CHANGELOG.md) for the behaviour changes, chiefly that
a review older than a node's last change no longer counts.

## Configuration

| Variable                 | Purpose                                                                                                                    |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------- |
| `KYO_BUNDLE_DIR`         | The bundle that is the catalogue (default: `bundle/` next to the database)                                                 |
| `KYO_DB_PATH`            | The SQLite index file                                                                                                      |
| `KYO_PROJECTS_DIR`       | The folders projects live in, joined with the path separator (default: `~/Projects`); a project's tag is its path below it |
| `KYO_DATA_DIR`           | Directory for `kyo_catalog.db` when `KYO_DB_PATH` is unset (default: the platform data dir, such as `~/.local/share/kyo`)  |
| `KYO_SYNC_AUTO`          | `0` turns off automatic sync, leaving it to `kyo-cli sync now` (default: on)                                               |
| `HINDSIGHT_API_BASE_URL` | Hindsight API, such as `http://localhost:8888`. Unset (the default), Hindsight is off                                      |
| `HINDSIGHT_API_KEY`      | Bearer token, for a Hindsight that requires one                                                                            |
| `HINDSIGHT_NAMESPACE`    | Hindsight namespace (default: `default`)                                                                                   |
| `HINDSIGHT_BANK`         | Hindsight memory bank (default: `kyo`)                                                                                     |
| `KYO_REFLECT_TIMEOUT`    | Seconds to wait for a reflection (default: `1200`); keep it above Hindsight's `HINDSIGHT_API_REFLECT_WALL_TIMEOUT`         |

## Safety

- **One writer at a time.** Writes hold an exclusive lock on
  `<database>.lock`, shared by every server process and the CLI, on Windows
  too.
- **No mass deletion by accident.** Deleting a file deletes its node. But
  if two or more files are gone and they are more than half the
  catalogue, which is what an unmounted or half-synced bundle looks like,
  every tool refuses and nothing is removed until you confirm with
  `refresh_okf_bundle(allow_mass_removal=True)` or
  `kyo-cli refresh --allow-mass-removal`.
- **The right bundle.** The index remembers which bundle it was built
  from, and refuses to refresh from another, such as a
  `KYO_BUNDLE_DIR` that is unset or out of date.
- **A file mid-edit is kept.** A concept that stops parsing keeps its last
  indexed version until it parses again.
- **Loopback by default.** The HTTP transports have no authentication, so
  a `--host` off loopback is refused unless you pass `--allow-remote`.
  Prefer 127.0.0.1 behind an authenticating proxy.

### Moving the bundle

`kyo-cli move_bundle <new_dir>` moves the bundle to a new folder and
points the index at it. The index, its links and its sync state are kept,
and nothing is re-indexed. If you already moved or copied the folder
yourself, the same command adopts it, provided it holds at least half of
the catalogue's concept files, so a wrong folder is never taken for it.
Then set `KYO_BUNDLE_DIR` to the new folder wherever Kyo runs and restart
running servers. Until you do, their tools fail with an error that names the
new folder.

## Hindsight

Hindsight is an optional add-on: Kyo works fully without it. To use it, run
[Hindsight](https://github.com/hindsightai/hindsight) however suits you,
and point Kyo at it. Setting `HINDSIGHT_API_BASE_URL` is what turns it on:

```bash
export HINDSIGHT_API_BASE_URL=http://your-hindsight-host:8888
export HINDSIGHT_API_KEY=...   # only if your instance requires one
curl "$HINDSIGHT_API_BASE_URL/v1/default/banks"
```

Before its first Hindsight request, Kyo checks that `GET /health` at that
URL answers like Hindsight (a JSON `status`). If another service answers on
that port, or nothing does, Hindsight calls fail with a message naming the
URL, and `sync_all_to_memory_systems` skips Hindsight and says why once.

Syncing is asynchronous: `sync_to_hindsight` queues the node and returns,
and `check_hindsight_sync_status` or the next `sync_all_to_memory_systems`
records when extraction finishes. Unchanged nodes are skipped, and the
memories of nodes deleted outside Kyo are removed on the next full sync.
Retiring a node works the same way: recall leaves it out once the node has
been synced again.
`sync_all --verify` also checks each node's document in Hindsight, resubmits
any that is missing or out of date, and reports documents in the bank that
no node owns, such as memories synced before Kyo sent node ids. It leaves
those in place, since the bank may hold memories Kyo didn't write.

Deleting a node contacts Hindsight only if the node was synced there. If
it was, and `HINDSIGHT_API_BASE_URL` is no longer set, the delete is
refused, since its memories can't be removed, unless you pass `local_only`
(`--local-only`).

## Running as a service

No system packaging ships with this repo. Run Kyo with uv (`uvx kyo-mcp`, or
`uv tool install kyo-mcp`) under whatever your system uses, such as a
systemd unit running
`kyo-mcp --transport streamable-http --host 127.0.0.1 --port 8000` with
`KYO_DATA_DIR` set to a writable directory. Kyo needs `mcp` 2.x. nixpkgs has
it from 26.11, but 26.05 has 1.x, so Nix users there should build from
`pkg/uv.lock` (with uv2nix, for example).

## Development

```bash
cd pkg
uv run pytest                     # the suite, including the OKF sample bundles
uv run pyright                    # types, for the package and the CLI
trunk check --no-fix              # linters (see .trunk/trunk.yaml)
```

```text
pkg/kyo_mcp/
  mcp_server.py     MCP tools
  cli.py            kyo-cli
  store.py          the bundle store: write the file, then index it
  database.py       SQLite index: schema, FTS5 search, sync state
  okf_schema.py     OKF v0.3 concept model and consumer rules
  bundle_format.py  paths, ids, links and path fields
  bundle.py         import, export and validation
  lint.py           the curation report
  review.py         the review queue, and the diff since a review
  briefing.py       project briefings
  graph.py          graph queries and dependency impact
  history.py        the optional git history of the bundle
  changes.py        what changed since a date
  recovery.py       restore one note from history
  sync.py           sync through a git remote
  merge.py          merge two devices' edits
  conflicts.py      list and settle sync conflicts
  doctor.py         local paths and sync checks
  editor.py         kyo-cli edit
  upgrade.py        v0.2 to v0.3 migration
  bridge.py         Hindsight and Mnemosyne
  claude_code.py    Claude Code memory import and SessionStart hook
  ontology.py       SKOS and Dublin Core, Turtle export
  vendor/           the OKF validator, unmodified
docs/
  SPEC.md           OKF v0.3, vendored
  OKF.md            how Kyo implements it
  THIRD_PARTY.md    sources and licenses of vendored files
  assets/           the emblem and README graphics (SVG), with the scripts
                    that build them: make_emblem.py, build_graphics.py
```

## Credits

- [Open Knowledge Format](https://github.com/open-knowledge-format/open-knowledge-format):
  the specification, its validator and its sample bundles, vendored under
  the Apache License 2.0 (see [docs/THIRD_PARTY.md](docs/THIRD_PARTY.md)).

## License

[Mozilla Public License 2.0](LICENSE). Files vendored from OKF keep
their Apache License 2.0 (see [docs/THIRD_PARTY.md](docs/THIRD_PARTY.md)).

## Contributing

Contributions are welcome, including AI-assisted ones. See
[CONTRIBUTING.md](CONTRIBUTING.md).
