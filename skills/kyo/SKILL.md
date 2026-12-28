---
name: kyo
description: Use Kyo, the user's long-term knowledge catalogue (an MCP server, tools named mcp__kyo__*), to recall and record durable knowledge across projects and sessions. Search it before starting work on a system, project, host, tool or recurring problem, and before answering "what do we know about", "how did we", "why did we" or "last time" questions. Record what was learned when a session settles something worth keeping (a decision and its reason, a fix and its root cause, a convention the user set, a lesson, a pattern). Also use it to link, update, retire or check the trust of what is already there.
---

# Kyo

Kyo is the user's knowledge catalogue: a folder of Open Knowledge Format
(OKF v0.3) markdown files, one per concept, indexed for search and graph
queries and served over MCP. It holds what is true across projects and
sessions: how systems are set up, why decisions were made, what broke and
why, conventions the user set. Other agents read and write the same
catalogue, and the user edits the files directly.

## When to use it

**Search first**, before work that may already be documented:

- Starting on a project, host, service or tool you haven't seen in this
  session.
- Debugging something that may have broken before.
- The user refers to the past: "last time", "we decided", "remember when",
  "what do we know about".
- Before writing a new concept, to update or link an existing one rather
  than create a near-duplicate.

**Record** when a session settles something a future session would need
and could not cheaply rediscover from the code or git history:

- A decision and its reason, especially a rejected alternative.
- A root cause, once confirmed, and the fix.
- A convention or preference the user stated.
- How a system is actually wired, when that isn't obvious from one repo.
- A lesson from a mistake, or a pattern that worked.

**Don't record** what the repo already says (code structure, README
content, commit history), guesses not yet confirmed, or things only the
current task needs. Never store secrets, credentials or tokens.

Kyo is for durable, cross-project knowledge. Notes about how to work with
the user within one project can stay in the client's own memory, but
anything another project, host or agent would benefit from belongs in Kyo.
If the session was told that Kyo replaces the client's memory (Kyo's
SessionStart hook says so), keep everything there instead of in memory
files, tagged with the project's path tag (`acme-web-app`); the `user`, `feedback`, `project`
and `reference` types match Claude Code's memory types.

## Searching

`mcp__kyo__search_knowledge(search_term="", concept_type="all", limit=20,
current_only=False, tags=None, status=None, verified_only=False,
trust_tier=None, stale_only=False)` (`query` also works in place of
`search_term`) ranks by weighted relevance (title,
description, tags, then body). Concepts matching every word come first; when
there are few, close ones matching some words follow, marked as partial
matches, so plain language works. Much weaker ones are listed last by ID and
title only; open one if its title fits. Other results show each
concept's description and, when the query matched in the body, a highlighted
match snippet; keep `limit` small (5 to 10) to keep context tight. Pass
`current_only=True` when you want what is true now: deprecated concepts are
replaced by their successors. Pass `tags=[...]` (with or without a
`search_term`) to narrow by exact tags, and use `mcp__kyo__catalogue_stats()`
to see what types and tags are in use.

Then read what matters with `mcp__kyo__get_kyo_node(node_id)`. Every tool takes
the ID that search shows, such as `decision/use-postgres`, or a `kyo-` id. Pass
the first: the user sees it in the tool call and can tell what you opened. For a large
concept, search shows its size and the sections that matched: read just those
with `sections=["Root cause"]`. Follow
`mcp__kyo__get_node_links(node_id)` to related concepts (or
`mcp__kyo__get_neighborhood(node_id, depth=2)` for the wider cluster). Treat what you
find as a lead, not ground truth: check `generated.at`, `stale_after` and
the trust tier (`mcp__kyo__get_node_trust_status`), and verify anything
load-bearing against the live system before acting on it.

## Writing

`mcp__kyo__create_kyo_node(title, description, concept_type, tags, body,
sources, stale_after, ...)`:

- **title**: a specific claim or name, findable by search: "Hindsight
  reflect takes about 16 minutes per concept", not "Hindsight notes".
- **description**: one or two sentences that answer the question on their
  own. Search results show it first.
- **concept_type**: the folder it goes in. In use: `concept` (the
  default), `lesson`, `pattern`, `incident`, `troubleshooting`, `fact`,
  `analysis`, `system`, and, for memories, `user`, `feedback`, `project`,
  `reference`.
- **body**: markdown with the detail: what, why, how it was verified, and
  dates as absolute dates.
- **sources**: where it came from, each `{"resource": ...}`: a file path,
  URL, commit or "session on 2026-12-07". Give at least one.
- **stale_after**: a date to re-check, for anything likely to drift
  (versions, measurements, temporary workarounds).
- **links**: the concepts it relates to, each
  `{"target_id": ..., "relation_type": ...}`. The answer names close existing concepts that aren't linked: link them,
  or, if one already covers this, update that one and retire the new one.

Prefer updating to creating. `mcp__kyo__update_kyo_node(node_id, ...)`
changes only the fields you pass (including `sources` and `ontology`).
`body` replaces the whole body; to change part of it, or after reading only
some sections, pass `old_text` and `new_text` instead.
Changing the content (title, description, type or body) means a human review
no longer counts, because the reviewer never read the new text (OKF §5.3);
tags, status, dates, sources and ontology don't affect that. When something
is replaced rather than corrected, create the new concept and set the old
one to `status="deprecated"` with `superseded_by` naming the new id.
A retitled or retyped concept keeps its file path;
`mcp__kyo__move_kyo_node(node_id)` moves it to match, and rewrites the links
that pointed at the old path.

Link a new concept with `links` as you create it, and existing ones with
`mcp__kyo__link_kyo_nodes(source_id, target_id,
relation_type)`. Relations in use: `references` (the default), `depends_on`,
`derives_from`, `relates_to`, `informed_by`, `enables`, `contains`. A
concept with no links is an orphan that only search will ever find.

## Trust

Every concept records who generated it and when. Its trust tier is
Unverified, Machine-Confirmed or Human-Reviewed, counting only reviews newer
than the last content change. Search results name the tier only when there is
a review. `mcp__kyo__verify_kyo_node` records a human
review: call it only when the user says they have reviewed the concept, and
it asks them to confirm in the client. If the client can't ask, the user
runs `kyo-cli verify_concept <node_id>` in a terminal. To work through what
waits for review, the user picks the `review_queue` prompt or runs
`kyo-cli review`. Never mark your own
work as reviewed.

## Housekeeping

- Upkeep is part of ordinary work. When a concept you read turns out to be
  wrong or out of date, check the facts, then correct or retire it in the
  same session. No lint check can find a wrong fact; only a reader can.
- `mcp__kyo__lint_catalogue()` reports what needs attention: broken links,
  sync conflicts, stale or unreviewed concepts, outdated reviews, duplicates, orphans,
  concepts without a description or sources. Run it when the user asks to tidy the
  catalogue, and fix what you can.
- A concept with `x-kyo-conflicts` was changed on two devices at once, and
  each entry holds both versions. Check which is right, put it in the
  concept with `mcp__kyo__update_kyo_node`, and pass `conflicts_settled=True`.
- If a session says Kyo sync is waiting for the user, tell them why. Never
  pass `--allow-mass-removal` or `--allow-secrets` to `kyo-cli sync` unless
  they say so.
- `mcp__kyo__delete_kyo_node` also deletes what was synced to Hindsight and
  Mnemosyne unless `local_only=True`. Deprecate rather than delete unless
  the user asks.

## Hindsight and Mnemosyne (optional)

Kyo is complete without them. Hindsight is on only when
`HINDSIGHT_API_BASE_URL` is set; otherwise its tools aren't offered, so
don't look for them. When configured, Kyo syncs concepts to Hindsight
(semantic recall) and Mnemosyne (spaced repetition). `mcp__kyo__recall_from_hindsight(query)`
searches by meaning when full-text search finds nothing. It recalls only
current knowledge; pass `current_only=False` to include deprecated nodes,
such as when asked what was believed before something changed.
`mcp__kyo__sync_to_hindsight` and `mcp__kyo__sync_to_mnemosyne` push one
concept; `mcp__kyo__check_hindsight_sync_status` settles a pending sync.

`mcp__kyo__trigger_reflection` and `mcp__kyo__trigger_consolidation` can run for many minutes,
longer than an MCP call should block. Run reflection from a shell in the
background instead, and check its log:

```bash
cd <kyo checkout>/pkg
uv run kyo-cli trigger_reflection --concept-id <id> > reflect-<id>.log 2>&1
```

## The files

The catalogue is plain markdown under `$KYO_BUNDLE_DIR`, one file per
concept in a folder named for its type. Reading a file directly is fine.
Editing one directly is fine too: Kyo re-indexes it on the next call. But
use the tools for changes, so ids, links and the `generated` stamp stay
consistent.

The catalogue is private. Don't copy its contents into public repositories,
issues or pull requests.
