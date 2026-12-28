"""Claude Code integration: bring Claude Code's own memory into Kyo, and a
SessionStart hook that puts Kyo in front of each session.

Claude Code keeps per-project memory as markdown files in
`~/.claude/projects/<project slug>/memory/`, one fact per file with
frontmatter (`name`, `description`, `metadata.type`) and an index,
MEMORY.md, that it loads into every session. Kyo can stand alongside it
(the hook adds what Kyo knows about the project) or replace it (the hook
also tells Claude to record in Kyo instead of the memory folder).

import_memory turns each memory file into a concept, tagged
`claude-memory` and with the project's tag, and turns `[[name]]`
references into typed links. Ids are derived from the project and the
memory's name, so importing again skips what is already there.
"""

import datetime
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import yaml
from kyo_mcp import database as db
from kyo_mcp import store, sync
from kyo_mcp.bundle_format import slugify
from kyo_mcp.common import freshness, now_iso, parse_instant
from kyo_mcp.lint import URGENT, lint_catalogue
from kyo_mcp.okf_schema import is_current_status, parse_frontmatter, trust_tier

MEMORY_TAG = "claude-memory"
GLOBAL_TAG = "global"
MEMORY_TYPES = {"user", "feedback", "project", "reference"}
LINK_RELATION = "references"
_WIKILINK = re.compile(r"\[\[([^\[\]|#]+)(?:[|#][^\[\]]*)?\]\]")
_INDEX_ENTRY = re.compile(r"^\s*[-*]\s*\[([^\]]+)\]\(([^)]+\.md)\)")


def default_memory_dirs() -> List[Path]:
    """Every project's memory folder under ~/.claude/projects."""
    root = Path.home() / ".claude" / "projects"
    return sorted(p for p in root.glob("*/memory") if p.is_dir())


def _encode(name: str) -> str:
    """How Claude Code names a project folder: every character other than
    a letter or digit becomes "-"."""
    return re.sub(r"[^A-Za-z0-9]", "-", name)


def _decode_slug(slug: str) -> Optional[Path]:
    """The directory a project slug was made from, found by walking the
    file system (the encoding is lossy: "-" stands for "/", "." and "-"
    alike). Windows slugs (`C--Users-me-proj` for drive C's Users/me/proj)
    are walked from their drive. None if no directory on this machine matches."""
    drive = re.match(r"([A-Za-z])--", slug)
    if drive:
        root, slug = Path(f"{drive.group(1)}:\\"), slug[2:]
    elif slug.startswith("-"):
        root = Path("/")
    else:
        return None

    def walk(base: Path, rest: str, depth: int) -> Optional[Path]:
        if not rest:
            return base
        if depth > 12:
            return None
        try:
            children = sorted(c for c in base.iterdir() if c.is_dir())
        except OSError:
            return None
        for child in children:
            encoded = "-" + _encode(child.name)
            if rest == encoded or rest.startswith(encoded + "-"):
                found = walk(child, rest[len(encoded) :], depth + 1)
                if found:
                    return found
        return None

    return walk(root, slug, 0)


ProjectsDirs = Optional[Iterable["str | Path"]]


def projects_dirs(given: ProjectsDirs = None) -> List[Path]:
    """The folders projects live in: `given` (as from --projects-dir),
    else `KYO_PROJECTS_DIR` (several joined with the path separator),
    else ~/Projects."""
    if given:
        dirs = [Path(d).expanduser() for d in given if str(d).strip()]
    else:
        raw = os.environ.get("KYO_PROJECTS_DIR", "")
        dirs = [Path(d).expanduser() for d in raw.split(os.pathsep) if d.strip()]
    return dirs or [Path.home() / "Projects"]


def project_parts(root: "str | Path", dirs: ProjectsDirs = None) -> List[str]:
    """A project folder's path below the projects folder that holds it
    (["acme", "web-app"]), else just its own name."""
    root = Path(root).expanduser()
    for base in projects_dirs(dirs):
        for candidate in (root, root.resolve()):
            try:
                rel = candidate.relative_to(base.expanduser().resolve())
            except ValueError:
                try:
                    rel = candidate.relative_to(base.expanduser())
                except ValueError:
                    continue
            if rel.parts:
                return list(rel.parts)
    return [root.name] if root.name else []


def project_tag(name: str) -> str:
    return slugify(name) or name.lower()


def path_tag(parts: Iterable[str]) -> str:
    """The tag for a project's path parts: ~/Projects/acme/
    web-app is `acme-web-app`."""
    return "-".join(t for t in (project_tag(p) for p in parts) if t)


def slug_tag(slug: str, dirs: ProjectsDirs = None) -> str:
    """The project tag for Claude Code's slug of a project folder: its
    path below the projects folder, as for the SessionStart hook. A slug
    no directory here matches (one from another machine) is read from
    what follows a projects folder's own path in it, else the segment
    after `Projects`, else its last segment."""
    found = _decode_slug(slug)
    if found is not None and found.name:
        return path_tag(project_parts(found, dirs))
    for base in projects_dirs(dirs):
        prefix = _encode(str(base)) + "-"
        if slug.startswith(prefix) and slug[len(prefix) :].strip("-"):
            return path_tag([slug[len(prefix) :]])
    parts = [part for part in slug.split("-") if part]
    lowered = [part.lower() for part in parts]
    if "projects" in lowered[:-1]:
        at = lowered.index("projects")
        return path_tag(parts[at + 1 :])
    return project_tag(parts[-1]) if parts else project_tag(slug)


def _memory_id(slug: str, name: str) -> str:
    digest = hashlib.sha256(f"{slug}/{name}".encode()).hexdigest()[:12]
    return f"kyo-cm-{digest}"


def _humanize(name: str) -> str:
    words = name.replace("_", "-").split("-")
    text = " ".join(w for w in words if w)
    return text[:1].upper() + text[1:]


def _index_titles(memory_dir: Path) -> Dict[str, str]:
    """file name -> title, from MEMORY.md's `- [Title](file.md) — hook`."""
    index = memory_dir / "MEMORY.md"
    titles: Dict[str, str] = {}
    try:
        lines = index.read_text(encoding="utf-8").splitlines()
    except OSError:
        return titles
    for line in lines:
        match = _INDEX_ENTRY.match(line)
        if match:
            titles[Path(match.group(2)).name] = match.group(1).strip()
    return titles


def _split(text: str) -> Tuple[Dict[str, Any], str]:
    try:
        meta, body = parse_frontmatter(text)
    except yaml.YAMLError:
        return {}, text
    return (meta if isinstance(meta, dict) else {}), body


def read_memories(memory_dir: Path) -> List[Dict[str, Any]]:
    """The memory files of one project, parsed (MEMORY.md, the index, is
    not a memory)."""
    memory_dir = Path(memory_dir).expanduser()
    slug = memory_dir.parent.name
    titles = _index_titles(memory_dir)
    memories = []
    for file in sorted(memory_dir.glob("*.md"), key=lambda f: f.name):
        if file.name == "MEMORY.md" or file.name.startswith("."):
            continue
        meta, body = _split(file.read_text(encoding="utf-8"))
        raw_nested = meta.get("metadata")
        nested = raw_nested if isinstance(raw_nested, dict) else {}
        name = str(meta.get("name") or file.stem)
        kind = nested.get("type") or meta.get("type")
        modified = nested.get("modified") or meta.get("modified")
        # YAML reads an unquoted timestamp as a datetime already.
        if isinstance(modified, datetime.datetime):
            when = (
                modified
                if modified.tzinfo
                else modified.replace(tzinfo=datetime.timezone.utc)
            )
        else:
            when = parse_instant(str(modified)) if modified else None
        memories.append(
            {
                "file": file,
                "slug": slug,
                "name": name,
                "id": _memory_id(slug, name),
                "title": titles.get(file.name) or _humanize(name),
                "description": str(meta.get("description") or "").strip(),
                "type": kind if kind in MEMORY_TYPES else "memory",
                "at": (
                    when.astimezone(datetime.timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                    if when
                    else now_iso()
                ),
                "body": body.strip() + "\n",
            }
        )
    return memories


def import_memory(
    memory_dirs: Optional[Iterable["str | Path"]] = None,
    project: Optional[str] = None,
    dry_run: bool = False,
    update: bool = False,
    db_path: Optional[Path] = None,
    projects_dir: ProjectsDirs = None,
) -> Dict[str, Any]:
    """Import Claude Code memory folders (default: every project's) into
    the catalogue. Each memory becomes a concept of its memory type (user,
    feedback, project, reference; "memory" when it has none), tagged
    `claude-memory` and with its project's tag, the project folder's path
    below the projects folder (`project` overrides it, for a single folder;
    `projects_dir` names the projects folders, in place of
    `KYO_PROJECTS_DIR`). `[[name]]` references become `references` links.
    The memory files are only read. A memory already imported is skipped
    unless `update=True`, in which case edited memories update their
    existing concepts. One whose concept can't be written just now, say
    because its file is being edited, is listed in `skipped`."""
    dirs = (
        [Path(d).expanduser() for d in memory_dirs]
        if memory_dirs
        else default_memory_dirs()
    )
    report: Dict[str, Any] = {
        "created": [],
        "updated": [],
        "existing": 0,
        "duplicates": [],
        "links": 0,
        "unresolved_links": [],
        "skipped": [],
        "projects": {},
    }
    parsed: List[Dict[str, Any]] = []
    for memory_dir in dirs:
        if not memory_dir.is_dir():
            raise FileNotFoundError(f"{memory_dir} is not a directory")
        memories = read_memories(memory_dir)
        tag = (
            project_tag(project)
            if project
            else slug_tag(memory_dir.parent.name, projects_dir)
        )
        for memory in memories:
            memory["project"] = tag
        report["projects"][str(memory_dir)] = {
            "project": tag,
            "memories": len(memories),
        }
        parsed += memories

    # One memory folder synced between machines shows up under each
    # machine's slug: keep the first copy of identical memories.
    seen: Dict[Tuple[str, str], Dict[str, Any]] = {}
    unique: List[Dict[str, Any]] = []
    for memory in parsed:
        key = (memory["name"], memory["body"])
        if key in seen:
            report["duplicates"].append(
                f"{memory['file']} (same as {seen[key]['file']})"
            )
            continue
        seen[key] = memory
        unique.append(memory)
    parsed = unique

    # [[name]] resolves within the memory's own project first.
    by_name: Dict[Tuple[str, str], str] = {
        (m["slug"], m["name"]): m["id"] for m in parsed
    }
    anywhere: Dict[str, str] = {m["name"]: m["id"] for m in parsed}

    skipped: Set[str] = set()

    def skip(memory: Dict[str, Any], error: ValueError) -> None:
        skipped.add(memory["id"])
        report["skipped"].append(
            {"id": memory["id"], "title": memory["title"], "error": str(error)}
        )

    with store.locked(db_path):
        store.refresh(db_path)
        if not dry_run:
            store.begin_action("Import Claude Code memory", db_path)
        for memory in parsed:
            existing = db.get_concept_by_id(memory["id"], db_path=db_path)
            if existing:
                if not update:
                    report["existing"] += 1
                    continue
                changed = (
                    existing.get("title") != memory["title"]
                    or (existing.get("description") or "") != memory["description"]
                    or existing.get("type") != memory["type"]
                    or (existing.get("body_text") or "").strip()
                    != memory["body"].strip()
                )
                if not changed:
                    report["existing"] += 1
                    continue
                if not dry_run:
                    try:
                        store.update_concept(
                            memory["id"],
                            {
                                "title": memory["title"],
                                "description": memory["description"] or None,
                                "type": memory["type"],
                                "generated": {"by": "claude-code", "at": memory["at"]},
                            },
                            body=memory["body"],
                            db_path=db_path,
                        )
                    except ValueError as e:
                        skip(memory, e)
                        continue
                report["updated"].append(
                    {
                        "id": memory["id"],
                        "title": memory["title"],
                        "type": memory["type"],
                    }
                )
                continue
            report["created"].append(
                {"id": memory["id"], "title": memory["title"], "type": memory["type"]}
            )
            if dry_run:
                continue
            concept = {
                "id": memory["id"],
                "type": memory["type"],
                "title": memory["title"],
                "description": memory["description"] or None,
                "tags": [MEMORY_TAG, memory["project"]],
                "status": "stable",
                "generated": {"by": "claude-code", "at": memory["at"]},
                "sources": [
                    {
                        "resource": f"claude-code-memory:{memory['slug']}/"
                        f"{memory['file'].name}"
                    }
                ],
            }
            store.save_concept(concept, memory["body"], create=True, db_path=db_path)

        if dry_run:
            return report
        for memory in parsed:
            for target_name in dict.fromkeys(_WIKILINK.findall(memory["body"])):
                target_name = target_name.strip()
                target = by_name.get((memory["slug"], target_name)) or anywhere.get(
                    target_name
                )
                if target is None or target == memory["id"]:
                    report["unresolved_links"].append(
                        f"{memory['name']} -> [[{target_name}]]"
                    )
                    continue
                if memory["id"] in skipped:
                    continue
                if not db.get_concept_by_id(target, db_path=db_path):
                    continue
                before = db.get_links(memory["id"], "out", db_path=db_path)
                try:
                    store.add_link(memory["id"], target, LINK_RELATION, db_path=db_path)
                except ValueError as e:
                    skip(memory, e)
                    continue
                if db.get_links(memory["id"], "out", db_path=db_path) != before:
                    report["links"] += 1
    return report


# --- SessionStart hook --------------------------------------------------------

TAG_NOTE = (
    " Tag what you record about this project `{tag}`, and a preference or "
    "rule that holds in every project `" + GLOBAL_TAG + "`."
)
OVERLAP_NOTE = (
    "Kyo (MCP tools mcp__kyo__*) is the user's long-term knowledge "
    "catalogue, shared across projects, hosts and agents. Search it "
    "(mcp__kyo__search_knowledge, small limit) before work on a project, "
    "host, service or recurring problem, and when the user refers to past "
    "work. Record durable cross-project knowledge there (a decision and its "
    "reason, a confirmed root cause, a convention the user set), updating "
    "an existing concept before creating a new one." + TAG_NOTE
)
UPKEEP_NOTE = (
    "Keep it true as you work: when a concept you read turns out to be wrong "
    "or out of date, check the facts, then correct it (update_kyo_node) or "
    "retire it (status deprecated, with superseded_by) in the same session. "
    "Ask before deleting one."
)
REPLACE_NOTE = (
    "Kyo (MCP tools mcp__kyo__*) is the user's long-term memory, in place "
    "of Claude Code's memory folder: do not write memory files. To "
    "remember something (who the user is, guidance they gave, project "
    "context, where to find things), search Kyo first "
    "(mcp__kyo__search_knowledge), update the matching concept if there is "
    "one, else create one with mcp__kyo__create_kyo_node. Search it before "
    "work on a project, host or recurring problem, and when the user refers "
    "to past work." + TAG_NOTE
)


def _project_root(cwd: Path) -> Path:
    """The enclosing git repository's root, else cwd itself. `.git` is a
    file in a worktree or submodule. As a folder it must have a HEAD: some
    tools leave an empty one, even in /tmp, and git ignores those too."""
    for folder in (cwd, *cwd.parents):
        git = folder / ".git"
        if git.is_file() or (git / "HEAD").exists():
            return folder
    return cwd


def _format_concept_line(row: Dict[str, Any]) -> str:
    badges: List[str] = []
    tier = trust_tier(row.get("verified"), row.get("generated"), row.get("revision"))
    if tier != "Unverified":
        badges.append(f"[{tier}]")
    if freshness(row.get("stale_after")) != "fresh":
        badges.append("[Stale]")
    prefix = (" ".join(badges) + " ") if badges else ""
    summary = row.get("description") or ""
    return (
        f"- {prefix}{row.get('title')} ({row.get('type')}, `{row.get('bundle_path') or row['id']}`)"
        + (f": {summary}" if summary else "")
    )


def _pick_current(
    rows: Iterable[Dict[str, Any]],
    by_path: Dict[str, Dict[str, Any]],
    picked: Dict[str, Dict[str, Any]],
    db_path: Optional[Path] = None,
) -> None:
    for row in rows:
        final = store.resolve_superseded(row, by_path, db_path=db_path)
        if is_current_status(final.get("status")):
            picked.setdefault(final["id"], final)


def _maintenance_line(db_path: Optional[Path] = None) -> str:
    """One line on what in the catalogue may mislead a reader, or ""."""
    report = lint_catalogue(limit=0, checks=URGENT, db_path=db_path)
    counts = [
        f"{name} {result['total']}"
        for name, result in report["checks"].items()
        if result["total"]
    ]
    if not counts:
        return ""
    return (
        f"Kyo upkeep waiting: {', '.join(counts)}. Don't start on it unasked; "
        "if the user has time for it, lint_catalogue lists the concepts."
    )


def session_context(
    cwd: "str | Path",
    replace_memory: bool = False,
    limit: int = 12,
    include_global: bool = True,
    maintenance: bool = True,
    db_path: Optional[Path] = None,
    projects_dir: ProjectsDirs = None,
) -> str:
    """What the SessionStart hook adds to a session: how to use Kyo, the
    current concepts about this project (following `superseded_by` for
    deprecated ones),
    cross-project `global`-tagged or `user`-type concepts, and a line each on
    upkeep that is waiting and on syncing that needs the user (unless `maintenance` is False).

    A project's tag is its folder's path below the projects folder
    (~/Projects/acme/api is `acme-api`). Concepts tagged with it come first,
    then those tagged with an enclosing folder's (`acme`), then those with the
    folder's bare name (`api`, its tag before Kyo used paths), then full-text
    matches for that name.
    """
    root = _project_root(Path(cwd).expanduser().resolve())
    name = root.name
    parts = project_parts(root, projects_dir)
    tag = path_tag(parts) or project_tag(name)
    enclosing = [path_tag(parts[:n]) for n in range(len(parts) - 1, 0, -1)]
    all_meta = db.query_catalog(db_path=db_path, include_body=False)
    by_path = {r["bundle_path"]: r for r in all_meta if r.get("bundle_path")}

    picked: Dict[str, Dict[str, Any]] = {}
    for wanted in dict.fromkeys([tag, *enclosing, project_tag(name)]):
        _pick_current(
            db.query_catalog(tags=[wanted], db_path=db_path, include_body=False),
            by_path,
            picked,
            db_path=db_path,
        )
    if len(picked) < limit and name:
        _pick_current(
            db.query_catalog(
                search_term=name,
                db_path=db_path,
                limit=limit * 2,
                include_body=False,
            ),
            by_path,
            picked,
            db_path=db_path,
        )
    rows = list(picked.values())
    lines = [(REPLACE_NOTE if replace_memory else OVERLAP_NOTE).format(tag=tag)]
    lines.append(UPKEEP_NOTE)
    if rows:
        shown = rows[:limit]
        more = f", {len(rows) - limit} more by search" if len(rows) > limit else ""
        lines.append("")
        lines.append(
            f"Kyo concepts about {tag} ({len(shown)} shown{more}; read one "
            "with mcp__kyo__get_kyo_node):"
        )
        lines.extend(_format_concept_line(row) for row in shown)

    if include_global:
        global_picked: Dict[str, Dict[str, Any]] = {}
        _pick_current(
            db.query_catalog(tags=[GLOBAL_TAG], db_path=db_path, include_body=False),
            by_path,
            global_picked,
            db_path=db_path,
        )
        _pick_current(
            db.query_catalog(type_filter="user", db_path=db_path, include_body=False),
            by_path,
            global_picked,
            db_path=db_path,
        )
        global_rows = [r for rid, r in global_picked.items() if rid not in picked]
        if global_rows:
            shown_global = global_rows[:limit]
            more_global = (
                f", {len(global_rows) - limit} more by search"
                if len(global_rows) > limit
                else ""
            )
            lines.append("")
            lines.append(
                f"Global Kyo concepts ({len(shown_global)} shown{more_global}):"
            )
            lines.extend(_format_concept_line(row) for row in shown_global)
    if maintenance:
        notices = [_maintenance_line(db_path), sync.problem(db_path)]
        if any(notices):
            lines.extend(["", *filter(None, notices)])
    return "\n".join(lines)


def session_start_hook(
    stdin_text: str,
    replace_memory: bool = False,
    limit: int = 12,
    include_global: bool = True,
    maintenance: bool = True,
    projects_dir: ProjectsDirs = None,
) -> str:
    """The JSON a Claude Code SessionStart hook prints: the session's
    context as additionalContext. The hook input's `cwd` names the
    project."""
    try:
        cwd = json.loads(stdin_text or "{}").get("cwd") or "."
    except (json.JSONDecodeError, AttributeError):
        cwd = "."
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": session_context(
                    cwd,
                    replace_memory=replace_memory,
                    limit=limit,
                    include_global=include_global,
                    maintenance=maintenance,
                    projects_dir=projects_dir,
                ),
            }
        }
    )
