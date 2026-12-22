"""The bundle's git history (kyo_mcp/history.py): one commit per write."""

import json
import shutil
import subprocess

import pytest
from kyo_mcp import history, store
from kyo_mcp.cli import run as cli_run

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def add(node_id, title, body="Body.\n", **fields):
    concept = {"id": node_id, "type": "t", "title": title, **fields}
    return store.save_concept(concept, body, create=True)


def commits():
    return history.log(store.history_repository(), store.bundle_dir(), limit=50)


def messages():
    return [c["message"] for c in commits()]


@pytest.fixture
def repo():
    history.init(store.history_repository(), store.bundle_dir())
    return store.history_repository()


def test_off_until_started():
    add("kyo-a", "A")
    assert not store.history_repository().exists()
    with pytest.raises(history.HistoryError, match="history init"):
        commits()


def test_init_commits_what_is_there_and_leaves_the_bundle_alone():
    add("kyo-a", "A")
    root = store.bundle_dir()
    before = sorted(root.rglob("*"))
    first = history.init(store.history_repository(), root)
    assert first["created"] and first["committed"]
    again = history.init(store.history_repository(), root)
    assert not again["created"] and not again["committed"]
    assert messages() == ["Start of history"]
    assert sorted(root.rglob("*")) == before


def test_each_write_is_one_commit(repo):
    add("kyo-a", "A")
    add("kyo-b", "B")
    store.add_link("kyo-b", "kyo-a", "references")
    store.add_link("kyo-b", "kyo-a", "references")  # already there: no commit
    store.update_concept("kyo-a", {"description": "New."})
    store.verify_concept("kyo-a", {"by": "me", "at": "2026-01-01T00:00:00Z"})
    store.move_concept("kyo-a", "x/a")  # rewrites kyo-b's link too
    store.remove_link("kyo-b", "kyo-a")
    store.add_link("kyo-b", "kyo-a", "references")
    store.delete_concept("kyo-a")  # and removes the link from kyo-b
    log = commits()
    assert [c["message"] for c in reversed(log)] == [
        "Create A (kyo-a)",
        "Create B (kyo-b)",
        "Link kyo-b to kyo-a (references)",
        "Update A (kyo-a)",
        "Review A (kyo-a)",
        "Move t/a to x/a (kyo-a)",
        "Unlink kyo-b from kyo-a",
        "Link kyo-b to kyo-a (references)",
        "Delete A (kyo-a)",
    ]
    assert log[0]["files"] == ["t/b.md", "x/a.md"]
    assert "t/b.md" in log[3]["files"]


def test_outside_edits_get_their_own_commit(repo):
    add("kyo-a", "A")
    file = store.concept_file("t/a")
    file.write_text(file.read_text() + "By hand.\n")
    (store.bundle_dir() / "notes.txt").write_text("not a concept\n")
    add("kyo-b", "B")
    assert messages()[:2] == ["Create B (kyo-b)", history.OUTSIDE_EDITS]
    assert commits()[0]["files"] == ["t/b.md"]

    # A read finds them too, without waiting for a write.
    file.write_text(file.read_text() + "Again.\n")
    store.refresh()
    assert messages()[0] == history.OUTSIDE_EDITS
    count = len(messages())
    store.refresh()
    assert len(messages()) == count


def test_a_failed_action_is_not_committed_as_done(repo, monkeypatch):
    add("kyo-a", "A")
    add("kyo-b", "B", body="[a](a.md)\n")
    real, calls = store.write_file, []

    def fail_second(file, content):
        calls.append(file)
        if len(calls) == 2:
            raise OSError("disk full")
        real(file, content)

    monkeypatch.setattr(store, "write_file", fail_second)
    with pytest.raises(OSError, match="disk full"):
        store.move_concept("kyo-a", "x/a")
    monkeypatch.setattr(store, "write_file", real)
    assert not [m for m in messages() if m.startswith("Move")]
    add("kyo-c", "C")  # the lock is clean, and what was left is kept apart
    assert messages()[:2] == ["Create C (kyo-c)", history.OUTSIDE_EDITS]


def test_a_git_failure_never_fails_the_write(repo, caplog):
    (repo / "index.lock").write_text("")
    assert add("kyo-a", "A")["title"] == "A"
    assert "saved but not committed" in caplog.text
    (repo / "index.lock").unlink()
    add("kyo-b", "B")
    assert messages()[:2] == ["Create B (kyo-b)", history.OUTSIDE_EDITS]


def test_ignores_the_users_git_setup(repo, tmp_path, monkeypatch):
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    ignore = tmp_path / "ignore"
    ignore.write_text("*.md\n")
    config = tmp_path / "gitconfig"
    config.write_text(
        f"[core]\n\thooksPath = {hooks.as_posix()}\n"
        f"\texcludesFile = {ignore.as_posix()}\n[commit]\n\tgpgSign = true\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    add("kyo-a", "A")
    assert messages()[0] == "Create A (kyo-a)"


def test_hidden_files_stay_out_and_plain_git_works(repo):
    hidden = store.bundle_dir() / ".sync"
    hidden.mkdir()
    (hidden / "state.md").write_text("x")
    add("kyo-a", "A")
    done = subprocess.run(
        ["git", f"--git-dir={repo}", "ls-files"],
        cwd=store.bundle_dir(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.split() == ["t/a.md"]


def test_begin_action_needs_the_lock():
    with pytest.raises(RuntimeError, match="lock"):
        store.begin_action("Nothing")


@pytest.mark.asyncio
async def test_tools_make_one_commit_each(repo):
    from kyo_mcp.mcp_server import create_kyo_node, update_kyo_node

    made = await create_kyo_node("Two\nlines", "D")
    node_id = made.split(": ", 1)[1].split(" ", 1)[0]
    await update_kyo_node(node_id, description="E")
    assert messages()[:2] == [
        f"Update Two lines ({node_id})",
        f"Create Two lines ({node_id})",
    ]


@pytest.mark.asyncio
async def test_an_import_is_one_commit(repo, tmp_path):
    source = tmp_path / "other"
    source.mkdir()
    for name in ("one", "two"):
        (source / f"{name}.md").write_text(f"---\ntype: t\ntitle: {name}\n---\n")
    assert await cli_run(["import_bundle", str(source)]) == 0
    assert messages()[0] == "Import the bundle other"
    assert commits()[0]["files"] == ["one.md", "two.md"]


@pytest.mark.asyncio
async def test_cli(capsys):
    assert await cli_run(["history", "log"]) == 1
    assert "history init" in capsys.readouterr().err
    assert await cli_run(["history", "init"]) == 0
    assert json.loads(capsys.readouterr().out)["created"]
    add("kyo-a", "A")
    assert await cli_run(["history", "log", "--limit", "1"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert entry["message"] == "Create A (kyo-a)" and entry["files"] == ["t/a.md"]
