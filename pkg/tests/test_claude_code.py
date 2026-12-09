"""Claude Code integration (kyo_mcp/claude_code.py): importing Claude
Code's memory folders, and the SessionStart hook."""

import json

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.claude_code import (
    import_memory,
    project_name,
    session_context,
    session_start_hook,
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


def test_project_name_falls_back_to_the_last_segment():
    assert project_name("-nowhere-at-all-myproj") == "myproj"
    assert project_name("d--Projects-MosaicShell") == "MosaicShell"


def test_project_name_decodes_an_existing_directory(tmp_path):
    project = tmp_path / "my-app.v2"
    project.mkdir()
    slug = str(project).replace("/", "-").replace(".", "-").replace("_", "-")
    assert project_name(slug) == "my-app.v2"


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
    assert "do not write memory files" in replace and "(myproj)" in replace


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
