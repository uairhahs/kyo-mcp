"""Moving the bundle: store.move_bundle and `kyo-cli move_bundle` point the
index at a new folder, moving it there or adopting one already moved, and
keep the index's rows and sync state."""

import json

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.cli import run as cli_run


@pytest.fixture
def catalogue(tmp_path, monkeypatch):
    old = tmp_path / "old"
    monkeypatch.setenv("KYO_BUNDLE_DIR", str(old))
    for node_id, title in (("n1", "One"), ("n2", "Two")):
        store.save_concept(
            {"id": node_id, "type": "concept", "title": title},
            f"# {title}\n",
            create=True,
        )
    db.set_sync_hash("n1", "hindsight", "h1")
    store.refresh()
    return old


def test_moves_the_folder_and_keeps_sync_state(catalogue, tmp_path, monkeypatch):
    new = tmp_path / "elsewhere" / "kb"
    report = store.move_bundle(new)
    assert report["action"] == "moved" and report["concepts"] == 2
    assert not catalogue.exists()
    assert (new / "concept" / "one.md").is_file()
    assert "KYO_BUNDLE_DIR" in report["next"]

    monkeypatch.setenv("KYO_BUNDLE_DIR", str(new))
    refreshed = store.refresh()
    assert refreshed["removed"] == 0 and refreshed["indexed"] == 0
    assert db.get_sync_hash("n1", "hindsight") == "h1"


def test_adopts_a_folder_moved_by_hand(catalogue, tmp_path, monkeypatch):
    new = tmp_path / "kb2"
    catalogue.rename(new)
    monkeypatch.setenv("KYO_BUNDLE_DIR", str(new))
    with pytest.raises(store.BundleMismatchError, match="move_bundle"):
        store.refresh()

    report = store.move_bundle(new)
    assert report["action"] == "adopted" and report["concepts"] == 2
    assert store.refresh()["removed"] == 0


def test_a_copy_is_adopted_and_the_original_left(catalogue, tmp_path):
    import shutil

    new = tmp_path / "copy"
    shutil.copytree(catalogue, new)
    report = store.move_bundle(new)
    assert report["action"] == "adopted"
    assert "left in place" in report["note"]
    assert (catalogue / "concept" / "one.md").is_file()


def test_refuses_a_folder_that_is_not_this_bundle(catalogue, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "notes.md").write_text("hello\n")
    with pytest.raises(store.BundleMoveError, match="0 of the catalogue's 2"):
        store.move_bundle(other)
    assert (catalogue / "concept" / "one.md").is_file()


def test_refuses_moving_into_itself(catalogue):
    with pytest.raises(store.BundleMoveError, match="into itself"):
        store.move_bundle(catalogue / "sub")


def test_stale_bundle_dir_names_the_real_one(catalogue, tmp_path, monkeypatch):
    """After a move, a client still configured with the old folder is told
    where the bundle is, not told to move it back."""
    new = tmp_path / "kb"
    store.move_bundle(new)
    with pytest.raises(store.BundleMismatchError) as error:
        store.refresh()
    assert "out of date" in str(error.value) and str(new) in str(error.value)
    assert not catalogue.exists(), "refresh must not recreate the old folder"


@pytest.mark.asyncio
async def test_cli_move_bundle_skips_the_refusing_refresh(
    catalogue, tmp_path, monkeypatch, capsys
):
    new = tmp_path / "kb2"
    catalogue.rename(new)
    monkeypatch.setenv("KYO_BUNDLE_DIR", str(new))
    assert await cli_run(["move_bundle", str(new)]) == 0
    assert json.loads(capsys.readouterr().out)["action"] == "adopted"
