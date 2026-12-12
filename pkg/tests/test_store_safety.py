"""Store safety: writes from several processes at once, and refusing a
refresh that would drop most of the catalogue (kyo_mcp/store.py)."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.cli import run as cli_run
from mcp.server.mcpserver.exceptions import ToolError

PKG_DIR = Path(__file__).parent.parent


def can_lock(path: Path) -> bool:
    """Whether a new descriptor can take the store's lock right now,
    without waiting."""
    fd = os.open(path, os.O_RDWR)
    try:
        if sys.platform == "win32":
            import msvcrt

            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return True
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
    finally:
        os.close(fd)


def save(node_id, title, body=None):
    return store.save_concept(
        {"id": node_id, "type": "concept", "title": title},
        body if body is not None else f"# {title}\n",
        create=True,
    )


def file_of(node_id) -> Path:
    return store.concept_file(db.get_concept_by_id(node_id)["bundle_path"])


def synced(node_id):
    """Pretend the node was synced, so removing it leaves a tombstone."""
    db.set_mnemosyne_memory_id(node_id, f"mem-{node_id}")


# --- Several processes writing one store ------------------------------------

WORKER = """
import sys, time
from pathlib import Path
from kyo_mcp import store

db_path, go, worker, count = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4])
while not go.exists():
    time.sleep(0.005)
for k in range(count):
    store.save_concept(
        {"id": f"kyo-w{worker}-{k}", "type": "concept", "title": f"Same title {k}"},
        f"# written by worker {worker}, node {k}\\n",
        create=True,
        db_path=db_path,
    )
"""


def test_concurrent_processes_creating_same_titles_lose_nothing(tmp_path):
    # Every worker creates nodes with the same titles, so each picks the
    # same path for them. Without a lock across processes one worker's
    # file replaced the other's, and the loser crashed on a duplicate id.
    db_path = tmp_path / "shared.db"
    go = tmp_path / "go"
    workers, count = 3, 15
    env = {**os.environ, "PYTHONPATH": str(PKG_DIR)}
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", WORKER, str(db_path), str(go), str(w), str(count)],
            env=env,
            stderr=subprocess.PIPE,
            text=True,
        )
        for w in range(workers)
    ]
    time.sleep(0.5)  # let every worker reach the start line
    go.touch()
    for proc in procs:
        _, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err

    store.refresh(db_path)
    rows = db.query_catalog(db_path=db_path)
    assert len(rows) == workers * count
    files = list(store.bundle_dir(db_path).rglob("*.md"))
    assert len(files) == workers * count
    for row in rows:
        _, worker, k = row["id"].split("-")
        text = store.concept_file(row["bundle_path"], db_path).read_text()
        assert f"written by worker {worker.removeprefix('w')}, node {k}" in text


def test_lock_is_reentrant_and_released():
    lock_file = store._lock_file(None)
    with store.locked():
        with store.locked():
            save("kyo-a", "A")  # takes the lock again inside
        # Still held: another open file description can't take it.
        assert not can_lock(lock_file)
    assert can_lock(lock_file)  # released
    assert store._held == {}


# --- Refusing to drop most of the catalogue -----------------------------------


@pytest.fixture
def four_synced_nodes():
    ids = ["kyo-a", "kyo-b", "kyo-c", "kyo-d"]
    for node_id in ids:
        save(node_id, node_id.upper())
        synced(node_id)
    return ids


def test_emptied_bundle_is_refused_and_nothing_removed(four_synced_nodes):
    # An unmounted drive leaves an empty directory at the same path.
    contents = {i: file_of(i).read_bytes() for i in four_synced_nodes}
    paths = {i: file_of(i) for i in four_synced_nodes}
    for path in paths.values():
        path.unlink()

    with pytest.raises(store.MassRemovalError, match="4 of 4 concept files"):
        store.refresh()
    assert all(db.get_concept_by_id(i) for i in four_synced_nodes)
    assert db.list_pending_deletions() == []

    # Remounted: everything is as it was.
    for node_id, path in paths.items():
        path.write_bytes(contents[node_id])
    assert store.refresh()["removed"] == 0
    assert len(db.query_catalog()) == 4


def test_more_than_half_gone_is_refused(four_synced_nodes):
    for node_id in four_synced_nodes[:3]:
        file_of(node_id).unlink()
    with pytest.raises(store.MassRemovalError, match="3 of 4"):
        store.refresh()
    assert len(db.query_catalog()) == 4


def test_half_or_fewer_gone_is_a_normal_deletion(four_synced_nodes):
    for node_id in four_synced_nodes[:2]:
        file_of(node_id).unlink()
    assert store.refresh()["removed"] == 2
    assert {t["node_id"] for t in db.list_pending_deletions()} == {"kyo-a", "kyo-b"}


def test_allow_mass_removal_confirms_it(four_synced_nodes):
    for node_id in four_synced_nodes:
        file_of(node_id).unlink()
    report = store.refresh(allow_mass_removal=True)
    assert report["removed"] == 4
    assert db.query_catalog() == []
    assert len(db.list_pending_deletions()) == 4


def test_moved_files_keeping_their_id_are_not_removals(four_synced_nodes):
    root = store.bundle_dir()
    for node_id in four_synced_nodes:
        old = file_of(node_id)
        new = root / "archive" / old.name
        new.parent.mkdir(exist_ok=True)
        old.rename(new)
    assert store.refresh()["removed"] == 0
    assert all(
        db.get_concept_by_id(i)["bundle_path"].startswith("archive/")
        for i in four_synced_nodes
    )


@pytest.mark.asyncio
async def test_tools_refuse_until_refresh_tool_confirms(four_synced_nodes):
    from kyo_mcp.mcp_server import refresh_okf_bundle, search_knowledge

    for node_id in four_synced_nodes:
        file_of(node_id).unlink()
    with pytest.raises(Exception, match="allow_mass_removal"):
        await search_knowledge("A")
    with pytest.raises(ToolError, match="allow_mass_removal"):
        await refresh_okf_bundle()
    assert len(db.query_catalog()) == 4

    report = await refresh_okf_bundle(allow_mass_removal=True)
    assert "removed: 4" in report
    assert "still to be deleted: 4" in report


@pytest.mark.asyncio
async def test_cli_refresh_needs_the_flag(four_synced_nodes, capsys):
    for node_id in four_synced_nodes:
        file_of(node_id).unlink()
    assert await cli_run(["refresh"]) == 1
    assert "--allow-mass-removal" in json.loads(capsys.readouterr().err)["error"]
    assert await cli_run(["search_concepts", "A"]) == 1
    capsys.readouterr()

    assert await cli_run(["refresh", "--allow-mass-removal"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] == 4
