"""The bundle's git history (kyo_mcp/history.py): one commit per write."""

import json
import shutil
import subprocess
import sys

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


def body(skip=1):
    """A commit message's lines below its subject, `skip` commits back."""
    text = history.run(
        store.history_repository(),
        store.bundle_dir(),
        "log",
        f"--skip={skip}",
        "--max-count=1",
        "--format=%b",
    )
    return text.decode().strip().split("\n")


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
    assert messages()[:2] == ["Create B (kyo-b)", "2 files: 1 created, 1 updated"]
    assert body() == [
        "Found in the files: from another device, a sync tool or an editor.",
        "",
        "- Create notes.txt",
        "- Update A (kyo-a)",
    ]
    assert commits()[0]["files"] == ["t/b.md"]

    # A read finds them too, without waiting for a write.
    file.write_text(file.read_text() + "Again.\n")
    store.refresh()
    assert messages()[0] == "Update A (kyo-a)"
    count = len(messages())
    store.refresh()
    assert len(messages()) == count


def test_a_failed_action_is_not_committed_as_done(repo, monkeypatch):
    add("kyo-a", "A")
    add("kyo-b", "B", body="[a](a.md)\n")
    real, calls = store.write_file, []

    def fail_midway(file, content):  # after the plan and the moved file
        calls.append(file)
        if len(calls) == 3:
            raise OSError("disk full")
        real(file, content)

    monkeypatch.setattr(store, "write_file", fail_midway)
    with pytest.raises(OSError, match="disk full"):
        store.move_concept("kyo-a", "x/a")
    monkeypatch.setattr(store, "write_file", real)
    assert not [m for m in messages() if m.startswith("Move")]
    add("kyo-c", "C")  # the lock is clean, and what was left is kept apart
    assert messages()[0] == "Create C (kyo-c)"
    assert body()[0].startswith("Found in the files")


def test_a_git_failure_never_fails_the_write(repo, caplog):
    (repo / "index.lock").write_text("")
    assert add("kyo-a", "A")["title"] == "A"
    assert "saved but not committed" in caplog.text
    (repo / "index.lock").unlink()
    add("kyo-b", "B")
    assert messages()[:2] == ["Create B (kyo-b)", "Create A (kyo-a)"]


def test_found_changes_are_named(repo):
    for name in "abcd":
        add(f"kyo-{name}", name.upper(), body=f"Text of {name}.\n")
    root = store.bundle_dir()
    a, b, c, d = (root / "t" / f"{name}.md" for name in "abcd")
    a.write_text(a.read_text().replace("status: stable", "status: deprecated"))
    b.write_text(b.read_text() + "More.\n")
    (root / "x").mkdir()
    c.rename(root / "x" / "c é.md")
    d.unlink()
    (root / "t" / "e.md").write_text("---\ntitle: [broken\n---\n")
    store.refresh()
    assert (
        messages()[0] == "5 files: 1 created, 1 updated, 1 retired, 1 moved, 1 deleted"
    )
    assert body(0)[2:] == [
        "- Create t/e.md",
        "- Update B (kyo-b)",
        "- Retire A (kyo-a)",
        "- Move C (kyo-c) from t/c.md to x/c é.md",
        "- Delete D (kyo-d)",
    ]


def test_a_long_list_of_found_changes_is_cut(repo):
    for i in range(60):
        (store.bundle_dir() / f"{i:02}.txt").write_text(str(i))
    history.commit_changes(repo, store.bundle_dir())
    assert messages()[0] == "60 files: 60 created"
    assert body(0)[-1] == "- and 10 more" and len(body(0)) == 53


def test_changes_that_cant_be_described_are_still_committed(repo, monkeypatch):
    def fail(*args):
        raise ValueError("no")

    monkeypatch.setattr(history, "_describe", fail)
    (store.bundle_dir() / "a.txt").write_text("a")
    assert history.commit_changes(repo, store.bundle_dir())
    assert messages()[0] == history.FOUND_CHANGES


@pytest.mark.skipif(sys.platform == "win32", reason="no executable flag")
def test_a_changed_file_mode_is_not_an_edit(repo):
    add("kyo-a", "A")
    file = store.concept_file("t/a")
    file.chmod(file.stat().st_mode ^ 0o111)
    # A history from before Kyo set this has git's default.
    for setting in ("false", "true"):
        subprocess.run(
            ["git", f"--git-dir={repo}", "config", "core.fileMode", setting], check=True
        )
        assert not history.commit_changes(repo, store.bundle_dir())
    history.init(repo, store.bundle_dir())
    plain = ["git", f"--git-dir={repo}", "status", "--porcelain"]
    assert subprocess.run(plain, capture_output=True, check=True).stdout == b""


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


async def test_recover_across_move(repo, capsys):
    add("a", "Alpha", "Old paragraph")
    rev = commits()[0]["commit"]
    store.move_concept("a", "new/place")
    store.update_concept("a", {"tags": ["keep"]}, "New paragraph")
    add("b", "Beta")
    before = store.read_concept_file("b")

    async def call(*args):
        assert await cli_run(["history", *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert "Old paragraph" in (await call("show", "a", "--at", rev))["markdown"]
    args = ("restore", "a", "--at", rev)
    preview = await call(*args)
    assert preview["path"] == "new/place" and not preview["applied"]
    assert "New paragraph" in store.read_concept_file("a")
    assert (await call(*args, "--apply", preview["preview"]))["applied"]
    assert messages()[0].startswith("Restore a")
    assert "keep" in store.read_concept_file("a")
    assert "Old paragraph" in store.read_concept_file("a")
    assert store.read_concept_file("b") == before


def test_restore_refuses_stale_preview_and_reused_path(repo):
    from kyo_mcp.recovery import recover

    add("a", "Alpha")
    rev = commits()[0]["commit"]
    token = recover("a", rev)["preview"]
    store.update_concept("a", {}, "Later")
    with pytest.raises(ValueError, match="preview changed"):
        recover("a", rev, apply=token)
    store.delete_concept("a")
    token = recover("a", rev)["preview"]
    add("b", "Alpha")
    with pytest.raises(ValueError, match="taken"):
        recover("a", rev, apply=token)


def test_history_works_where_another_tool_syncs(capsys):
    """A device that refuses Kyo's sync is told how to start a history, and
    it then records what the other tool brings in, enough for a review diff."""
    from kyo_mcp import database as db
    from kyo_mcp import sync
    from kyo_mcp.doctor import diagnose
    from kyo_mcp.review import review_diff

    sync.refuse("another tool syncs these notes")
    store.save_concept(
        {"id": "kyo-gasket", "type": "note", "title": "Gasket", "description": "d"},
        "Size 14.\n",
        create=True,
    )
    store.verify_concept("kyo-gasket", {"by": "alice", "at": "2026-01-01T00:00:00Z"})
    before = diagnose()
    assert before["ok"] and "history init" in before["history"]["next"]
    with pytest.raises(ValueError, match="history init"):
        review_diff(db.get_concept_by_id("kyo-gasket"))

    result = history.init(store.history_repository(), store.bundle_dir())
    assert result["created"] and not sync.offer()
    assert diagnose()["history"]["next"] is None

    row = db.get_concept_by_id("kyo-gasket")
    file = store.concept_file(row["bundle_path"])
    file.write_text(file.read_text().replace("Size 14", "Size 30"))
    store.refresh()
    diff = review_diff(db.get_concept_by_id("kyo-gasket"))
    assert "-Size 14." in diff and "+Size 30." in diff
    log = history.log(store.history_repository(), store.bundle_dir())
    assert "kyo-gasket" in str(log[0])
