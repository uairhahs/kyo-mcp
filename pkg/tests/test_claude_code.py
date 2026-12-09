"""Claude Code integration (kyo_mcp/claude_code.py): importing Claude
Code's memory folders, and the SessionStart hook."""

import json
import os
import re

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.claude_code import (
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
        f"---\nname: {name}\ndescription: {description}\n{meta}---\n\n{body}\n"
    )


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
        "- [Commit on main](commit-on-main.md) — no side branches\n"
    )
    return folder


def test_slug_tag_decodes_an_existing_directory(tmp_path):
    project = tmp_path / "my-app.v2"
    project.mkdir()
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(project))
    assert slug_tag(slug) == "my-app-v2"


def test_slug_tag_is_the_path_below_projects():
    assert slug_tag("d--Projects-Acme-web-app") == ("acme-web-app")
    assert slug_tag("-nowhere-at-all-myproj") == "myproj"
    assert slug_tag("d--Projects-MosaicShell") == "mosaicshell"
    # The first `Projects` segment: one inside the path is part of it.
    assert slug_tag("d--Projects-acme-projects-site") == "acme-projects-site"


def test_import_tags_a_nested_project_with_its_path(tmp_path, monkeypatch):
    projects = tmp_path / "Projects"
    monkeypatch.setenv("KYO_PROJECTS_DIR", str(projects))
    project = projects / "acme" / "api"
    project.mkdir(parents=True)
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(project))
    folder = tmp_path / "claude" / slug / "memory"
    folder.mkdir(parents=True)
    memory_file(folder, "one", "One", "Body.")
    report = import_memory([folder])
    assert report["projects"][str(folder)]["project"] == "acme-api"
    assert db.query_catalog()[0]["tags"] == ["claude-memory", "acme-api"]


@pytest.mark.asyncio
async def test_cli_projects_dir_sets_the_tag_for_one_run(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("KYO_PROJECTS_DIR", raising=False)
    work = tmp_path / "work"
    project = work / "Acme" / "api"
    project.mkdir(parents=True)
    folder = tmp_path / "claude" / re.sub(r"[^A-Za-z0-9]", "-", str(project)) / "memory"
    folder.mkdir(parents=True)
    memory_file(folder, "one", "One", "Body.")
    code = await cli_run(
        ["import_claude_memory", str(folder), "--projects-dir", str(work)]
    )
    assert code == 0
    assert db.query_catalog()[0]["tags"] == ["claude-memory", "acme-api"]
    assert "KYO_PROJECTS_DIR" not in os.environ


def test_slug_from_another_machine_uses_the_projects_dir_path(tmp_path):
    slug = "-srv-code-Acme-api"  # /srv/code does not exist here
    assert slug_tag(slug, ["/srv/code"]) == "acme-api"
    assert slug_tag(slug) == "api"


def test_hook_projects_dir_matches_the_import(tmp_path):
    work = tmp_path / "work"
    project = work / "Acme" / "api"
    (project / ".git").mkdir(parents=True)
    folder = tmp_path / "claude" / re.sub(r"[^A-Za-z0-9]", "-", str(project)) / "memory"
    folder.mkdir(parents=True)
    memory_file(folder, "one", "One fact", "Body.")
    import_memory([folder], projects_dir=[work])
    stdin = json.dumps({"cwd": str(project)})
    with_dir = session_start_hook(stdin, projects_dir=[work])
    assert "One fact" in with_dir and "acme-api" in with_dir


def test_hook_still_finds_concepts_tagged_with_the_bare_name(tmp_path, monkeypatch):
    projects = tmp_path / "Projects"
    monkeypatch.setenv("KYO_PROJECTS_DIR", str(projects))
    cwd = projects / "acme" / "api"
    (cwd / ".git").mkdir(parents=True)
    concept("kyo-old", "Tagged before path tags", ["claude-memory", "api"])
    concept("kyo-new", "Path tagged", ["acme-api"])
    text = session_context(cwd)
    assert text.index("Path tagged") < text.index("Tagged before path tags")


def test_global_preferences_are_capped_global_first(tmp_path):
    for n in range(20):
        concept(f"kyo-u{n}", f"User fact {n}", ["claude-memory"], "user")
    concept("kyo-g", "Global rule", ["global"], "feedback")
    cwd = tmp_path / "myproj"
    (cwd / ".git").mkdir(parents=True)
    text = session_context(cwd)
    section = text.split("global preferences")[1].split("\n\n")[0]
    assert section.count("\n- ") == 16  # 15 listed and the "more" line
    assert section.index("Global rule") < section.index("User fact")
    assert "6 more not listed" in section


@pytest.mark.asyncio
async def test_cli_rejects_a_negative_limit(capsys):
    with pytest.raises(SystemExit):
        await cli_run(["hook", "session-start", "--limit", "-1"])


def concept(cid, title, tags=(), kind="concept"):
    store.save_concept(
        {
            "id": cid,
            "type": kind,
            "title": title,
            "tags": list(tags),
            "status": "stable",
        },
        f"# {title}\n",
        create=True,
    )


def test_session_context_uses_the_path_tag_parents_and_globals(tmp_path, monkeypatch):
    projects = tmp_path / "Projects"
    monkeypatch.setenv("KYO_PROJECTS_DIR", str(projects))
    cwd = projects / "acme" / "web-app"
    (cwd / ".git").mkdir(parents=True)
    concept("kyo-a", "Platform fact", ["acme-web-app"])
    concept("kyo-b", "Company fact", ["acme"])
    concept("kyo-c", "Commit only when asked", ["global"], "feedback")
    concept("kyo-d", "Who the user is", ["claude-memory", "torii"], "user")
    concept("kyo-e", "Other project", ["torii"])
    text = session_context(cwd)
    assert "`acme-web-app`" in text  # the tag advised
    globals_at = text.index("global preferences")
    project_at = text.index("Kyo concepts about acme-web-app")
    assert globals_at < text.index("Commit only when asked") < project_at
    assert globals_at < text.index("Who the user is") < project_at
    assert project_at < text.index("Platform fact") < text.index("Company fact")
    assert "Other project" not in text


def test_session_context_lists_every_tagged_concept_by_default(tmp_path):
    for n in range(20):
        concept(f"kyo-{n}", f"Fact {n}", ["myproj"])
    cwd = tmp_path / "myproj"
    (cwd / ".git").mkdir(parents=True)
    assert "(20 listed;" in session_context(cwd)
    short = session_context(cwd, limit=12)
    assert "(12 listed; 8 more not listed" in short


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
    assert (memory / "commit-on-main.md").read_text().startswith("---\nname:")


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
        (twin / file.name).write_text(file.read_text())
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
    (cwd / ".git").mkdir(parents=True)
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
