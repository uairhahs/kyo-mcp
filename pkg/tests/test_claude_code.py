"""Claude Code integration (kyo_mcp/claude_code.py): importing Claude
Code's memory folders, and the SessionStart hook."""

import io
import json
import re

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.claude_code import (
    _project_root,
    import_memory,
    session_context,
    session_start_hook,
    slug_tag,
)
from kyo_mcp.cli import run as cli_run


def memory_file(folder, name, description, body, kind="feedback"):
    meta = f"metadata:\n  type: {kind}\n  modified: 2026-11-21T18:55:20.720Z\n"
    if kind is None:
        meta = "metadata:\n  node_type: memory\n"
    (folder / f"{name}.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n{meta}---\n\n{body}\n",
        encoding="utf-8",
    )


def git_repository(folder):
    (folder / ".git").mkdir(parents=True)
    (folder / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


@pytest.fixture
def memory(tmp_path):
    folder = tmp_path / "claude" / "-nowhere-at-all-myproj" / "memory"
    folder.mkdir(parents=True)
    memory_file(
        folder,
        "commit-on-main",
        "Commit straight to main",
        "No side branches.\n\nSee [[release-notes]].",
    )
    memory_file(
        folder, "release-notes", "Date the changelog", "Before tagging.", "project"
    )
    memory_file(folder, "untyped", "No type", "Plain.", None)
    (folder / "MEMORY.md").write_text(
        "- [Commit on main](commit-on-main.md) — no side branches\n",
        encoding="utf-8",
    )
    return folder


def slug_of(folder):
    return re.sub(r"[^A-Za-z0-9]", "-", str(folder))


def test_slug_tag_decodes_an_existing_directory(tmp_path):
    project = tmp_path / "my-app.v2"
    project.mkdir()
    assert slug_tag(slug_of(project)) == "my-app-v2"


def test_slug_tag_of_another_machines_folder():
    assert slug_tag("d--Projects-Acme-web-app") == "acme-web-app"
    assert slug_tag("d--Projects-MosaicShell") == "mosaicshell"
    # The first `Projects` segment: a later one is part of the path.
    assert slug_tag("d--Projects-acme-projects-site") == "acme-projects-site"
    assert slug_tag("-nowhere-at-all-myproj") == "myproj"
    assert slug_tag("-srv-code-Acme-api") == "api"
    assert slug_tag("-srv-code-Acme-api", ["/srv/code"]) == "acme-api"


def test_nested_projects_with_one_name_stay_apart(tmp_path, monkeypatch):
    """The import and the hook agree on each project's tag."""
    projects = tmp_path / "Projects"
    monkeypatch.setenv("KYO_PROJECTS_DIR", str(projects))
    folders = []
    for company in ("Acme", "Globex"):
        git_repository(projects / company / "api")
        folder = tmp_path / "claude" / slug_of(projects / company / "api") / "memory"
        folder.mkdir(parents=True)
        memory_file(folder, "deploys", f"{company} deploys", f"{company} body.")
        folders.append(folder)
    report = import_memory(folders)
    assert [p["project"] for p in report["projects"].values()] == [
        "acme-api",
        "globex-api",
    ]
    text = session_context(projects / "Acme" / "api", limit=1)
    assert "`acme-api`" in text and "about acme-api (1 shown" in text
    assert "Acme deploys" in text and "Globex deploys" not in text


def test_hook_lists_path_then_enclosing_then_bare_tags(tmp_path, monkeypatch):
    projects = tmp_path / "Projects"
    monkeypatch.setenv("KYO_PROJECTS_DIR", str(projects))
    cwd = projects / "acme" / "web-app"
    git_repository(cwd)
    for cid, title, tag in (
        ("path", "Path fact", "acme-web-app"),
        ("company", "Company fact", "acme"),
        ("bare", "Bare name fact", "web-app"),
        ("other", "Unrelated fact", "torii"),
    ):
        store.save_concept(
            {"id": cid, "type": "concept", "title": title, "tags": [tag]},
            "Body.",
            create=True,
        )
    text = session_context(cwd)
    order = [text.index(t) for t in ("Path fact", "Company fact", "Bare name fact")]
    assert order == sorted(order)
    assert "Unrelated fact" not in text


async def test_projects_dir_flag_sets_the_tag_for_one_run(
    tmp_path, monkeypatch, capsys
):
    project = tmp_path / "work" / "Acme" / "api"
    git_repository(project)
    folder = tmp_path / "claude" / slug_of(project) / "memory"
    folder.mkdir(parents=True)
    memory_file(folder, "one", "One fact", "Body.")
    flag = ["--projects-dir", str(tmp_path / "work")]
    assert await cli_run(["import_claude_memory", str(folder), *flag]) == 0
    assert db.query_catalog()[0]["tags"] == ["claude-memory", "acme-api"]
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"cwd": str(project)})))
    assert await cli_run(["hook", "session-start", *flag]) == 0
    assert "about acme-api" in capsys.readouterr().out


def test_import_creates_typed_tagged_linked_concepts(memory):
    report = import_memory([memory])
    assert len(report["created"]) == 3 and report["links"] == 1
    rows = {r["title"]: r for r in db.query_catalog()}
    commit = rows["Commit on main"]  # title from MEMORY.md
    assert commit["type"] == "feedback"
    assert commit["tags"] == ["claude-memory", "myproj"]
    assert commit["generated"] == {"by": "claude-code", "at": "2026-11-21T18:55:20Z"}
    assert rows["Release notes"]["type"] == "project"
    assert rows["Untyped"]["type"] == "memory"
    links = db.get_links(commit["id"], "out")
    assert [(link["target_id"], link["relation_type"]) for link in links] == [
        (rows["Release notes"]["id"], "references")
    ]
    # The memory files are only read.
    assert (
        (memory / "commit-on-main.md")
        .read_text(encoding="utf-8")
        .startswith("---\nname:")
    )


def test_import_again_skips_what_is_there(memory):
    import_memory([memory])
    memory_file(memory, "new-one", "Added later", "Later.")
    report = import_memory([memory])
    assert [c["title"] for c in report["created"]] == ["New one"]
    assert report["existing"] == 3 and report["links"] == 0


def test_identical_memories_from_two_machines_import_once(memory, tmp_path):
    twin = tmp_path / "claude" / "d--Projects-myproj" / "memory"
    twin.mkdir(parents=True)
    for file in memory.glob("*.md"):
        (twin / file.name).write_bytes(file.read_bytes())
    report = import_memory([memory, twin])
    assert len(report["created"]) == 3 and len(report["duplicates"]) == 3


def test_dry_run_writes_nothing(memory):
    report = import_memory([memory], dry_run=True)
    assert len(report["created"]) == 3
    assert db.query_catalog() == []


def test_unresolved_wikilinks_are_reported(memory):
    memory_file(memory, "dangling", "x", "See [[nowhere]].")
    report = import_memory([memory])
    assert report["unresolved_links"] == ["dangling -> [[nowhere]]"]


def test_session_context_lists_project_concepts_first(memory, tmp_path):
    import_memory([memory])
    store.save_concept(
        {
            "id": "kyo-other",
            "type": "concept",
            "title": "Unrelated",
            "status": "stable",
        },
        "# Unrelated\n",
        create=True,
    )
    store.save_concept(
        {
            "id": "kyo-old",
            "type": "concept",
            "title": "myproj old",
            "status": "deprecated",
        },
        "# old\n",
        create=True,
    )
    cwd = tmp_path / "work" / "myproj"
    git_repository(cwd)
    (cwd / "src").mkdir()
    text = session_context(cwd / "src")
    assert "Kyo concepts about myproj" in text
    assert "Commit on main (feedback" in text
    assert "Unrelated" not in text and "myproj old" not in text
    assert "do not write memory files" not in text
    replace = session_context(cwd, replace_memory=True)
    assert "do not write memory files" in replace and "`myproj`" in replace


def test_session_start_hook_prints_additional_context(memory, tmp_path):
    import_memory([memory])
    out = json.loads(session_start_hook(json.dumps({"cwd": str(tmp_path / "myproj")})))
    hook = out["hookSpecificOutput"]
    assert hook["hookEventName"] == "SessionStart"
    assert "Commit on main" in hook["additionalContext"]


@pytest.mark.asyncio
async def test_cli_hook_never_fails_the_session(monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("bundle unmounted")

    monkeypatch.setattr(store, "refresh", boom)
    assert await cli_run(["hook", "session-start"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "" and "bundle unmounted" in captured.err


def test_import_update_refreshes_edited_memories_and_handles_crlf(memory):
    import_memory([memory])
    # Rewrite with CRLF and BOM to exercise parse_frontmatter.
    (memory / "release-notes.md").write_bytes(
        (
            "\ufeff---\r\nname: release-notes\r\ndescription: Updated desc\r\n"
            "metadata:\r\n  type: project\r\n  modified: 2026-12-10T10:00:00Z\r\n"
            "---\r\n\r\nUpdated body.\r\n"
        ).encode("utf-8")
    )

    skipped = import_memory([memory])
    assert skipped["updated"] == [] and skipped["existing"] == 3

    dry = import_memory([memory], update=True, dry_run=True)
    assert [u["title"] for u in dry["updated"]] == ["Release notes"]

    updated = import_memory([memory], update=True)
    assert [u["title"] for u in updated["updated"]] == ["Release notes"]
    rows = {r["title"]: r for r in db.query_catalog()}
    assert rows["Release notes"]["description"] == "Updated desc"
    assert rows["Release notes"]["body_text"].strip() == "Updated body."

    # Running update again with no further edits reports existing.
    noop = import_memory([memory], update=True)
    assert noop["updated"] == [] and noop["existing"] == 3


def test_session_context_includes_global_stale_trust_and_superseded(tmp_path):
    store.save_concept(
        {
            "id": "kyo-new",
            "type": "concept",
            "title": "Current Guide",
            "description": "Use this one",
            "status": "stable",
            "stale_after": "2000-01-01",
            "generated": {"by": "kyo-mcp/0.3.5", "at": "2026-01-01T00:00:00Z"},
            "verified": [{"by": "human:alice", "at": "2026-01-02T00:00:00Z"}],
        },
        "# Current Guide\n",
        create=True,
    )
    new_path = db.get_concept_by_id("kyo-new")["bundle_path"]
    store.save_concept(
        {
            "id": "kyo-old",
            "type": "concept",
            "title": "Old Guide",
            "tags": ["myproj"],
            "status": "deprecated",
            "superseded_by": f"/{new_path}.md",
        },
        "# Old Guide\n",
        create=True,
    )
    store.save_concept(
        {
            "id": "kyo-global",
            "type": "feedback",
            "title": "Global Style Rule",
            "tags": ["global"],
            "status": "stable",
        },
        "# Style\n",
        create=True,
    )
    store.save_concept(
        {
            "id": "kyo-user",
            "type": "user",
            "title": "User Profile",
            "status": "stable",
        },
        "# Profile\n",
        create=True,
    )

    cwd = tmp_path / "myproj"
    cwd.mkdir()
    text = session_context(cwd, replace_memory=True)
    assert "[Human-Reviewed] [Stale] Current Guide" in text
    assert "Old Guide" not in text
    assert "Global Kyo concepts (2 shown):" in text
    assert "Global Style Rule" in text
    assert "User Profile" in text

    no_global = session_context(cwd, include_global=False)
    assert "Global Kyo concepts" not in no_global


def test_session_context_says_what_upkeep_is_waiting(tmp_path):
    concept = {"type": "concept", "title": "Lonely", "description": "No links."}
    store.save_concept({"id": "kyo-a", **concept}, "Body.\n", create=True)
    store.save_concept(
        {"id": "kyo-r", "type": "t", "title": "Retired", "status": "deprecated"},
        "Body.\n",
        create=True,
    )
    text = session_context(tmp_path)
    # The rule is always there. An orphan, or a concept retired with nothing
    # to replace it, isn't worth a line in every session.
    assert "Keep it true as you work" in text
    assert "Kyo upkeep waiting" not in text

    store.save_concept({"id": "kyo-b", **concept}, "Body.\n", create=True)
    store.save_concept(
        {"id": "kyo-c", "type": "t", "title": "Old", "stale_after": "2000-01-01"},
        "Body.\n",
        create=True,
    )
    assert "Kyo upkeep waiting: stale 1, duplicates 1." in session_context(tmp_path)
    assert "Kyo upkeep waiting" not in session_context(tmp_path, maintenance=False)


@pytest.mark.asyncio
async def test_hook_can_leave_out_the_maintenance_line(tmp_path, capsys, monkeypatch):
    store.save_concept(
        {"id": "kyo-c", "type": "t", "title": "Old", "stale_after": "2000-01-01"},
        "Body.\n",
        create=True,
    )
    monkeypatch.setattr("sys.stdin", None)
    assert await cli_run(["hook", "session-start"]) == 0
    assert "Kyo upkeep waiting" in capsys.readouterr().out
    assert await cli_run(["hook", "session-start", "--no-maintenance"]) == 0
    out = capsys.readouterr().out
    assert "additionalContext" in out and "Kyo upkeep waiting" not in out


def test_import_update_passes_over_a_concept_being_edited(memory):
    created = import_memory([memory])["created"]
    for file in memory.glob("*.md"):
        if file.name != "MEMORY.md":
            file.write_text(file.read_text(encoding="utf-8") + "\nMore.\n", "utf-8")
    busy = next(c["id"] for c in created if "main" in c["title"])
    draft = store.concept_file(db.get_concept_by_id(busy)["bundle_path"])
    draft.write_text("---\ntype: [\n---\nDraft\n", encoding="utf-8")

    report = import_memory([memory], update=True)

    assert [s["id"] for s in report["skipped"]] == [busy]
    assert "differs from the index" in report["skipped"][0]["error"]
    assert {u["id"] for u in report["updated"]} == {c["id"] for c in created} - {busy}
    assert "Draft" in draft.read_text(encoding="utf-8")


def test_an_empty_git_folder_is_not_a_project_root(tmp_path):
    work = tmp_path / "repo" / "sub"
    work.mkdir(parents=True)
    (tmp_path / ".git").mkdir()  # left by some tool; git ignores it
    assert _project_root(work) == work
    git = tmp_path / "repo" / ".git"
    git.write_text("gitdir: elsewhere\n", encoding="utf-8")  # a worktree
    assert _project_root(work) == tmp_path / "repo"
    git.unlink()
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert _project_root(work) == tmp_path / "repo"
