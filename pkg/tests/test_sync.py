"""Syncing devices through a git remote (kyo_mcp/sync.py). Each device is a
folder with its own database and bundle; the remote is a bare repository."""

import json
import os
import random
import re
import shutil
import subprocess
import sys

import pytest
from kyo_mcp import database as db
from kyo_mcp import history, store, sync
from kyo_mcp.cli import run as cli_run
from kyo_mcp.lint import lint_catalogue

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
TOKEN = "ghp_" + "a1B2" * 9  # made up, and split so no scanner takes it for one


class Device:
    def __init__(self, folder):
        self.db = folder / "k.db"
        self.bundle = store.bundle_dir(self.db)
        self.name = folder.name

    def add(self, node_id, body="Body.\n", **fields):
        concept = {"id": node_id, "type": "t", "title": node_id, **fields}
        store.save_concept(concept, body, create=True, db_path=self.db)

    def edit(self, node_id, body=None, at=None, **fields):
        if at:
            fields["generated"] = {"by": "x/1", "at": at}
        assert store.update_concept(node_id, fields, body, db_path=self.db)

    def body(self, node_id):
        store.refresh(self.db)
        row = db.get_concept_by_id(node_id, db_path=self.db)
        return row and row["body_text"]

    def files(self):
        return {
            p.relative_to(self.bundle).as_posix(): p.read_bytes()
            for p in self.bundle.rglob("*")
            if p.is_file()
        }

    def sync(self, **options):
        return sync.sync_now(self.db, **options)

    def git(self, *args):
        repo = store.history_repository(self.db)
        return history.run(repo, self.bundle, *args).decode()


def git(*args):
    subprocess.run(["git", *map(str, args)], check=True, capture_output=True)


@pytest.fixture
def remote(tmp_path):
    git("init", "--bare", "--quiet", tmp_path / "remote.git")
    return str(tmp_path / "remote.git")


@pytest.fixture
def new(tmp_path):
    def make(name):
        (tmp_path / name).mkdir()
        return Device(tmp_path / name)

    return make


@pytest.fixture
def pair(new, remote):
    """Two devices that share four concepts."""
    a, b = new("a"), new("b")
    for n in range(4):
        a.add(f"kyo-{n}", f"One {n}.\n\nTwo {n}.\n")
    sync.setup(remote, "laptop", a.db)
    sync.join(remote, "desk top", b.db)
    assert a.files() == b.files()
    return a, b


def settle(*devices):
    for device in (*devices, *devices):
        device.sync()
    assert all(d.files() == devices[0].files() for d in devices)


def test_writes_reach_the_other_device(pair):
    a, b = pair
    a.add("kyo-new", "New.\n")
    a.edit("kyo-0", "Changed.\n")
    store.delete_concept("kyo-1", db_path=a.db)
    store.move_concept("kyo-2", "moved/two", db_path=a.db)
    assert a.sync()["pushed"]
    result = b.sync()
    assert result["received"] == 3 and result["removed"] == 2 and not result["pushed"]
    assert a.files() == b.files() and "moved/two.md" in b.files()
    assert b.body("kyo-new") == "New.\n" and b.body("kyo-1") is None
    assert not b.git("status", "--porcelain")
    assert a.sync() == b.sync()  # nothing left to do
    assert "Kyo (laptop)" in b.git("log", "--format=%an")


def test_both_changed_the_same_and_different_things(pair):
    a, b = pair
    a.edit("kyo-0", "One, a.\n\nTwo 0.\n", tags=["a"])
    b.edit("kyo-0", "One 0.\n\nTwo, b.\n", tags=["b"])
    a.edit("kyo-1", "A's.\n", at="2026-02-01T00:00:00Z")
    b.edit("kyo-1", "B's.\n", at="2026-03-01T00:00:00Z")
    a.sync()
    assert b.sync()["conflicts"] == ["kyo-1"]
    settle(a, b)
    assert a.body("kyo-0") == "One, a.\n\nTwo, b.\n"
    assert a.body("kyo-1") == "B's.\n"
    assert lint_catalogue(checks=["conflicts"], db_path=a.db)["findings"] == 1
    store.settle_conflicts("kyo-1", db_path=a.db)
    settle(a, b)
    assert lint_catalogue(checks=["conflicts"], db_path=b.db)["findings"] == 0


def test_edits_made_outside_kyo_are_synced(pair):
    a, b = pair
    (a.bundle / "notes.txt").write_bytes(b"plain\r\n")
    a.sync()
    b.sync()
    assert (b.bundle / "notes.txt").read_bytes() == b"plain\r\n"


def test_offline_writes_go_out_later(pair, remote, tmp_path):
    a, b = pair
    (tmp_path / "remote.git").rename(tmp_path / "away")
    a.edit("kyo-0", "Offline.\n")
    with pytest.raises(sync.SyncError, match="can't reach"):
        a.sync()
    state = sync.status(a.db)
    assert state["waiting_to_push"] == 1 and state["error"] and not state["needs_you"]
    assert sync.problem(a.db) == ""  # being offline is ordinary
    (tmp_path / "away").rename(tmp_path / "remote.git")
    a.sync()
    assert sync.status(a.db)["error"] is None
    b.sync()
    assert b.body("kyo-0") == "Offline.\n"


def test_a_push_that_loses_the_race_merges_again(pair, monkeypatch):
    a, b = pair
    a.edit("kyo-0", "From a.\n")
    b.edit("kyo-1", "From b.\n")
    real, raced = sync._Repo.network, []

    def network(self, *args):
        if args[0] == "push" and self.db_path == a.db and not raced:
            raced.append(1)
            b.sync()
        return real(self, *args)

    monkeypatch.setattr(sync._Repo, "network", network)
    # The remote's own lock is per device here, so b can sync inside a's.
    assert a.sync()["pushed"] and raced
    monkeypatch.undo()
    settle(a, b)
    assert a.body("kyo-1") == "From b.\n" and b.body("kyo-0") == "From a.\n"


def test_a_write_during_a_merge_is_not_lost(pair, monkeypatch):
    a, b = pair
    a.edit("kyo-0", "From a.\n")
    a.sync()
    real, wrote = sync.merge_bundles, []

    def merge(*args):
        if not wrote:
            wrote.append(1)
            b.edit("kyo-1", "Meanwhile.\n")
        return real(*args)

    monkeypatch.setattr(sync, "merge_bundles", merge)
    b.edit("kyo-2", "From b.\n")
    b.sync()
    settle(a, b)
    assert a.body("kyo-1") == "Meanwhile.\n" and a.body("kyo-2") == "From b.\n"


def test_stopped_halfway_through_writing(pair, monkeypatch):
    a, b = pair
    for n in range(4):
        a.edit(f"kyo-{n}", f"From a {n}.\n")
    a.sync()
    b.edit("kyo-0", tags=["b"])
    real, count = store.write_file, []

    def write_file(file, content):
        if file.suffix == ".md":
            count.append(1)
            if len(count) == 3:
                raise KeyboardInterrupt
        real(file, content)

    monkeypatch.setattr(store, "write_file", write_file)
    with pytest.raises(KeyboardInterrupt):
        b.sync()
    monkeypatch.undo()
    monkeypatch.setenv("KYO_SYNC_AUTO", "0")
    settle(a, b)
    assert [a.body(f"kyo-{n}") for n in range(4)] == [
        f"From a {n}.\n" for n in range(4)
    ]
    assert lint_catalogue(checks=["conflicts"], db_path=a.db)["findings"] == 0


class TestMassRemoval:
    def test_an_emptied_bundle_is_not_spread(self, pair):
        a, b = pair
        for file in a.bundle.rglob("*.md"):
            file.unlink()
        with pytest.raises(sync.SyncBlocked, match="unmounted"):
            a.sync()
        assert sync.status(a.db)["needs_you"]
        assert "waiting for the user" in sync.problem(a.db)
        b.sync()
        assert len(b.files()) == 4

    def test_a_deliberate_one_waits_on_the_other_device(self, pair):
        a, b = pair
        for n in range(3):
            store.delete_concept(f"kyo-{n}", db_path=a.db)
        with pytest.raises(sync.SyncBlocked, match="remove 3 of 4 .* from the remote"):
            a.sync()
        a.sync(allow_mass_removal=True)
        with pytest.raises(sync.SyncBlocked, match="remove 3 of 4 concepts here"):
            b.sync()
        assert b.body("kyo-0")  # still works, unlike a refused refresh
        b.sync(allow_mass_removal=True)
        assert len(b.files()) == 1 and b.body("kyo-3")


class TestSecrets:
    def test_a_secret_in_a_note_is_not_pushed(self, pair):
        a, b = pair
        a.edit("kyo-0", f"Token: {TOKEN}\n")
        with pytest.raises(sync.SyncBlocked, match="GitHub token") as e:
            a.sync()
        assert "t/kyo-0.md" in str(e.value) and TOKEN not in str(e.value)

        # Taking it out is enough, though it is still in this device's commits.
        a.edit("kyo-0", "Token: in the password manager.\n")
        a.add("kyo-9")
        assert a.sync()["pushed"]
        assert TOKEN not in a.git("log", "-p", sync.TRACKING)
        assert TOKEN in a.git("log", "-p", "--glob=refs/kyo/kept")
        settle(a, b)
        assert b.body("kyo-0") == "Token: in the password manager.\n"
        assert b.body("kyo-9")

    def test_a_false_alarm_can_be_allowed(self, pair):
        a, b = pair
        a.edit("kyo-0", f"Example: {TOKEN}\n")
        a.sync(allow_secrets=True)
        b.sync()
        b.edit("kyo-1", "Other.\n")  # what is published isn't checked again
        assert b.sync()["pushed"]

    def test_setup_checks_the_whole_history(self, new, remote):
        a = new("a")
        a.add("kyo-0", f"{TOKEN}\n")
        history.init(store.history_repository(a.db), a.bundle)
        a.edit("kyo-0", "Gone.\n")
        sync.setup(remote, "laptop", a.db)
        assert TOKEN not in a.git("log", "-p", sync.TRACKING)


class TestConnecting:
    def test_setup_needs_an_empty_remote_and_join_a_full_one(self, pair, new, remote):
        c = new("c")
        c.add("kyo-c")
        with pytest.raises(sync.SyncError, match="already has something"):
            sync.setup(remote, "c", c.db)
        assert not sync.configured(c.db)
        with pytest.raises(sync.SyncError, match="already syncs"):
            sync.setup(remote, "a", pair[0].db)

    def test_join_an_empty_or_unrelated_remote(self, new, remote, tmp_path):
        a = new("a")
        with pytest.raises(sync.SyncError, match="no catalogue yet"):
            sync.join(remote, "a", a.db)
        code = tmp_path / "code"
        git("init", "-q", "-b", "main", code)
        (code / "README.md").write_text("# Code\n")
        git("-C", code, "add", ".")
        who = ("-c", "user.name=x", "-c", "user.email=x@localhost")
        git("-C", code, *who, "commit", "-qm", "x")
        git("-C", code, "push", "-q", remote, "main")
        with pytest.raises(sync.SyncError, match="not a Kyo catalogue"):
            sync.join(remote, "a", a.db)
        assert not sync.configured(a.db) and a.files() == {}

    def test_join_merges_what_is_already_here(self, pair, new, remote):
        a, _ = pair
        c = new("c")
        c.add("kyo-c", "Only here.\n")
        c.add("kyo-0", "Another version.\n")
        history.init(store.history_repository(c.db), c.bundle)
        assert sync.join(remote, "c", c.db)["conflicts"] == ["kyo-0"]
        settle(a, c)
        assert a.body("kyo-c") == "Only here.\n" and len(a.files()) == 5

    def test_join_knows_old_copies_from_new_notes(self, pair, new, remote):
        a, b = pair
        c = new("c")
        shutil.copytree(a.bundle, c.bundle)  # as another sync tool leaves it
        c.add("kyo-c", "Only here.\n")  # so the histories share no commit
        history.init(store.history_repository(c.db), c.bundle)
        store.delete_concept("kyo-0", db_path=a.db)
        store.delete_concept("kyo-1", db_path=a.db)
        a.edit("kyo-2", "Newer.\n")
        a.sync()
        c.edit("kyo-1", "Edited here since.\n")
        result = sync.join(remote, "c", c.db)
        settle(a, b, c)
        assert a.body("kyo-0") is None  # an old copy doesn't undo a deletion
        assert a.body("kyo-1") == "Edited here since.\n"  # an edit does
        assert result["restored"] == result["conflicts"] == ["kyo-1"]
        assert c.body("kyo-2") == "Newer.\n" and a.body("kyo-c") == "Only here.\n"

    def test_a_separate_history_is_refused_without_join(self, pair, new, remote):
        c = new("c")
        c.add("kyo-c")
        repo = store.history_repository(c.db)
        history.init(repo, c.bundle)
        c.git("remote", "add", sync.REMOTE, remote)
        (repo / history.DEVICE_FILE).write_text("c")
        with pytest.raises(sync.SyncBlocked, match="separate history"):
            c.sync()

    @pytest.mark.parametrize(
        "url",
        ["", "-x", "ext::sh -c id", "https://me:pw@x.test/r", "https://tok@x.test/r"],
    )
    def test_urls_that_are_refused(self, new, url):
        a = new("a")
        a.add("kyo-a")
        with pytest.raises(sync.SyncError):
            sync.setup(url, "a", a.db)
        assert not sync.configured(a.db)

    def test_the_remote_cannot_be_in_the_bundle(self, new):
        a = new("a")
        a.add("kyo-a")
        with pytest.raises(sync.SyncError, match="own folder"):
            sync.setup(str(a.bundle / "r.git"), "a", a.db)

    @pytest.mark.parametrize("device", ["", "a\nb", "<x>", "-x", "x" * 41])
    def test_device_labels_that_are_refused(self, new, remote, device):
        with pytest.raises(sync.SyncError, match="label"):
            sync.setup(remote, device, new("a").db)

    @pytest.mark.parametrize(
        "url, asked",
        [
            ("git@forge.test:me/kyo.git", "https://forge.test/me/kyo.git"),
            ("ssh://git@forge.test:2222/me/kyo.git", "https://forge.test/me/kyo.git"),
            ("https://forge.test/me/kyo.git", "https://forge.test/me/kyo.git"),
        ],
    )
    def test_a_public_remote_is_refused(self, new, monkeypatch, url, asked):
        a = new("a")
        a.add("kyo-a")
        real, seen = subprocess.run, []

        def run(command, **options):
            if command[:2] == ["git", "ls-remote"]:
                seen.append(command[-1])
                assert "GIT_ASKPASS" not in options["env"]
                return subprocess.CompletedProcess(command, 0, b"", b"")
            return real(command, **options)

        monkeypatch.setenv("GIT_ASKPASS", "leaks")
        monkeypatch.setattr(subprocess, "run", run)
        with pytest.raises(sync.SyncError, match="anyone can read"):
            sync.setup(url, "a", a.db)
        assert seen == [asked]

    def test_stop_keeps_everything_and_join_resumes(self, pair, remote):
        a, b = pair
        before = b.files()
        assert sync.stop(b.db) == {"stopped": True}
        assert sync.status(b.db) == {"configured": False} and b.files() == before
        a.edit("kyo-0", "Later.\n")
        store.delete_concept("kyo-1", db_path=a.db)
        a.sync()
        sync.join(remote, "b", b.db)
        assert a.files() == b.files()  # the deletion holds: the history is shared


class TestHostileRemote:
    def push(self, device, entries):
        """Push a commit with raw tree entries on top of the remote's."""
        blob = device.git("rev-parse", f"{sync.TRACKING}:t/kyo-0.md").strip()
        lines = "".join(f"{e.format(blob=blob)}\n" for e in entries)
        repo = store.history_repository(device.db)
        tree = history.run(
            repo, device.bundle, "mktree", "--missing", stdin=lines.encode()
        )
        parent = device.git("rev-parse", sync.TRACKING).strip()
        commit = device.git(
            "commit-tree", tree.decode().strip(), "-p", parent, "-m", "x"
        ).strip()
        device.git("push", "-q", sync.REMOTE, f"{commit}:refs/heads/main")

    def test_links_and_hidden_files_are_not_taken(self, pair):
        a, b = pair
        tree = a.git("rev-parse", "HEAD:t").strip()
        self.push(
            a,
            [
                f"040000 tree {tree}\tt",
                "120000 blob {blob}\tlink.md",
                "100644 blob {blob}\t.hidden",
            ],
        )
        b.sync()
        assert set(b.files()) == {f"t/kyo-{n}.md" for n in range(4)}

    def test_a_path_out_of_the_bundle_is_refused(self, pair):
        a, b = pair
        tree = a.git("rev-parse", "HEAD:t").strip()
        self.push(a, [f"040000 tree {tree}\tt", f"040000 tree {tree}\t.."])
        with pytest.raises(sync.SyncError):
            b.sync()
        assert not list(b.bundle.parent.glob("*.md"))

    @pytest.mark.skipif(sys.platform == "win32", reason="links need privileges")
    def test_a_linked_folder_here_is_not_written_through(self, pair, tmp_path):
        a, b = pair
        (tmp_path / "elsewhere").mkdir()
        os.symlink(tmp_path / "elsewhere", b.bundle / "u")
        a.add("kyo-u", bundle_path="u/x")
        a.sync()
        with pytest.raises(sync.SyncBlocked, match="through a link"):
            b.sync()
        assert not list((tmp_path / "elsewhere").iterdir())

    def test_a_rewritten_remote_is_refused(self, pair):
        a, b = pair
        a.edit("kyo-0", "More.\n")
        a.sync()
        b.sync()
        a.git("push", "-q", "--force", sync.REMOTE, "HEAD~1:refs/heads/main")
        with pytest.raises(sync.SyncBlocked, match="rewritten"):
            b.sync()
        with pytest.raises(sync.SyncBlocked, match="rewritten"):  # not just once
            b.sync()

    def test_dates_in_the_future_are_pointed_out(self, pair):
        a, b = pair
        a.edit("kyo-0", "Later.\n", at="2099-01-01T00:00:00Z")
        a.sync()
        assert "t/kyo-0.md" in b.sync()["warnings"][0]
        # A background sync has no one to tell, so it is kept for the next session.
        b.sync()
        assert "t/kyo-0.md" in sync.status(b.db)["warnings"][0]
        assert "clock" in sync.problem(b.db)
        a.edit("kyo-0", "Corrected.\n", at="2026-01-01T00:00:00Z")
        a.sync()
        b.sync()
        assert "warnings" not in sync.status(b.db) and not sync.problem(b.db)


@pytest.mark.skipif(sys.platform == "win32", reason="links need privileges")
def test_links_in_the_bundle_stay_local(pair):
    a, b = pair
    os.symlink(a.bundle / "t/kyo-0.md", a.bundle / "alias.md")
    a.edit("kyo-0", "Edited.\n")
    settle_files = b.files()
    a.sync()
    b.sync()
    assert "alias.md" not in b.files() and b.files() != settle_files
    assert (a.bundle / "alias.md").is_symlink()
    before = a.git("rev-parse", "HEAD")
    a.sync()
    assert a.git("rev-parse", "HEAD") == before  # and cause no commits


@pytest.mark.parametrize("seed", range(4))
def test_three_devices_agree_and_lose_nothing(new, remote, seed):
    rng = random.Random(seed)  # noqa: S311 - reproducible, not secret
    devices = [new(name) for name in "abc"]
    devices[0].add("kyo-0", "0\n1\n2\n3\n")
    devices[0].add("kyo-1", "0\n1\n2\n3\n")
    sync.setup(remote, "a", devices[0].db)
    for device in devices[1:]:
        sync.join(remote, device.name, device.db)
    written = set()
    for n in range(24):
        device = rng.choice(devices)
        token = f"token{n}x"
        store.refresh(device.db)
        kind = rng.choice(["add", "insert", "insert", "move", "sync", "sync"])
        ids = [r["id"] for r in db.query_catalog(db_path=device.db)]
        if kind == "add":
            device.add(f"kyo-n{n}", f"{token}\n", title=rng.choice(["Same", token]))
            written.add(token)
        elif kind == "insert":
            node_id = rng.choice(ids)
            lines = (device.body(node_id) or "").splitlines(keepends=True)
            lines.insert(rng.randrange(len(lines) + 1), f"{token}\n")
            day = rng.randrange(1, 28)
            device.edit(node_id, "".join(lines), at=f"2026-03-{day:02}T00:00:00Z")
            written.add(token)
        elif kind == "move":
            path = f"{rng.choice('uvw')}/{n}"
            store.move_concept(rng.choice(ids), path, db_path=device.db)
        else:
            device.sync()
    settle(*devices)
    text = b"".join(devices[0].files().values()).decode()
    assert written <= set(re.findall(r"token\d+x", text))
    assert all(not d.git("status", "--porcelain") for d in devices)


class TestAutomatic:
    def test_the_worker_syncs_after_a_write(self, pair, monkeypatch):
        a, b = pair
        monkeypatch.setattr(sync, "SETTLE", 0.05)
        worker = sync.Worker(a.db)
        done = sync.threading.Event()
        real = sync.sync_now

        def sync_now(*args, **options):
            result = real(*args, **options)
            if result["pushed"]:
                done.set()
            return result

        monkeypatch.setattr(sync, "sync_now", sync_now)
        worker.start()
        try:
            a.edit("kyo-0", "Automatic.\n")
            assert done.wait(20)
        finally:
            worker.stop()
        assert not store.on_commit
        b.sync()
        assert b.body("kyo-0") == "Automatic.\n"

    async def test_commands_start_one_only_with_reason(self, monkeypatch, capsys):
        started = []
        real = subprocess.Popen

        def popen(command, **options):
            if command[0] == sys.executable:
                return started.append(command)
            return real(command, **options)

        monkeypatch.setattr(subprocess, "Popen", popen)
        monkeypatch.setenv("KYO_SYNC_AUTO", "1")
        assert await cli_run(["create_concept", "A", "a"]) == 0
        assert not started  # not set up
        repo = store.history_repository()
        history.init(repo, store.bundle_dir())
        history.run(repo, store.bundle_dir(), "remote", "add", sync.REMOTE, "gone")
        (repo / history.DEVICE_FILE).write_text("x")
        assert await cli_run(["stats"]) == 0  # never synced: due
        sync._save_state(None, tried=sync.now_iso())
        assert await cli_run(["stats"]) == 0  # just tried, nothing written
        assert len(started) == 1
        assert await cli_run(["create_concept", "B", "b"]) == 0
        assert len(started) == 2
        assert await cli_run(["sync", "status"]) == 0
        assert len(started) == 2
        monkeypatch.setenv("KYO_SYNC_AUTO", "0")
        assert await cli_run(["create_concept", "C", "c"]) == 0
        assert len(started) == 2


async def test_the_commands(new, remote, capsys):
    async def cli(*args):
        code = await cli_run(["sync", *args])
        out = capsys.readouterr()
        return code, json.loads(out.out or out.err)

    b = new("b")
    store.save_concept({"id": "kyo-a", "type": "t", "title": "A"}, "x\n", create=True)
    assert (await cli("status")) == (0, {"configured": False})
    assert (await cli("setup", remote))[0] == 1  # no label
    code, result = await cli("setup", remote, "--device", "laptop")
    assert code == 0 and result["pushed"] and result["device"] == "laptop"
    sync.join(remote, "b", b.db)
    b.edit("kyo-a", "From b.\n")
    b.sync()
    code, result = await cli("now")
    assert code == 0 and result["received"] == 1
    code, result = await cli("status")
    assert result["waiting_to_push"] == 0 and result["last_synced"]
    assert (await cli("stop")) == (0, {"stopped": True})
    assert (await cli("now"))[0] == 1


class TestRun:
    @pytest.fixture(autouse=True)
    def quick(self, monkeypatch):
        monkeypatch.setattr(sync, "SETTLE", 0.05)
        monkeypatch.setattr(sync, "POLL", 0.02)

    @pytest.fixture
    def run(self):
        """Watch a device in the background until the test ends."""
        running = []

        def start(device, **options):
            stopped = sync.threading.Event()
            thread = sync.threading.Thread(
                target=sync.watch,
                args=(device.db,),
                kwargs={**options, "stopped": stopped},
            )
            thread.start()
            running.append((thread, stopped))
            return thread

        yield start
        for thread, stopped in running:
            stopped.set()
            thread.join(20)
            assert not thread.is_alive()

    def until(self, check):
        for _ in range(400):
            if check():
                return
            sync.time.sleep(0.05)
        raise AssertionError("it never happened")

    def pushed(self, device):
        git_dir = device.git("config", "--get", f"remote.{sync.REMOTE}.url").strip()
        done = subprocess.run(
            ["git", f"--git-dir={git_dir}", "log", "-p", "main"], capture_output=True
        )
        return done.stdout.decode()

    def test_files_another_tool_brings_are_pushed(self, pair, run, monkeypatch):
        a, _ = pair
        syncs, finished = [], []
        real = sync.sync_now

        def counted(*args):
            syncs.append(1)
            result = real(*args)
            finished.append(1)
            return result

        monkeypatch.setattr(sync, "sync_now", counted)
        run(a, pull_every=0)
        # A change during a sync is rightly followed by another one.
        self.until(lambda: finished)
        file = a.bundle / "t/kyo-0.md"
        (a.bundle / "t/kyo-9.md.!sync").write_bytes(b"half")  # still arriving
        file.write_bytes(file.read_bytes() + b"Brought by another tool.\n")
        self.until(lambda: "Brought by another tool." in self.pushed(a))
        assert "half" not in self.pushed(a)
        count = len(syncs)
        sync.time.sleep(0.5)
        assert len(syncs) == count  # nothing changes, so nothing runs

    def test_it_retries_and_pulls(self, pair, run, monkeypatch, tmp_path):
        a, b = pair
        monkeypatch.setattr(sync, "min", lambda *_: 0.1, raising=False)  # no backoff
        (tmp_path / "remote.git").rename(tmp_path / "away")
        a.edit("kyo-0", "Offline.\n")
        run(a, pull_every=0.1)
        self.until(lambda: sync.status(a.db)["error"])
        (tmp_path / "away").rename(tmp_path / "remote.git")
        self.until(lambda: "Offline." in self.pushed(a))
        b.edit("kyo-1", "From b.\n")
        b.sync()
        self.until(lambda: b"From b." in a.files()["t/kyo-1.md"])

    def test_it_ends_when_sync_is_stopped(self, pair, run, monkeypatch):
        a, _ = pair
        ready = sync.threading.Event()
        original = sync.sync_now

        def initial_sync(db_path):
            result = original(db_path)
            ready.set()
            return result

        monkeypatch.setattr(sync, "sync_now", initial_sync)
        thread = run(a)
        assert ready.wait(20)
        sync.stop(a.db)
        thread.join(20)
        assert not thread.is_alive()

    def test_it_needs_setup(self, new):
        with pytest.raises(sync.SyncError, match="not set up"):
            sync.watch(new("a").db)

    def test_a_problem_is_told_once_a_day(self, pair, monkeypatch):
        a, _ = pair
        told = []
        real = subprocess.run

        def fake(command, **options):
            if command[0] != "tell":
                return real(command, **options)
            told.append(command[1:])
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(subprocess, "run", fake)
        a.edit("kyo-0", f"{TOKEN}\n")
        with pytest.raises(sync.SyncBlocked):
            a.sync()
        sync._tell(a.db, "tell")
        sync._tell(a.db, "tell")
        assert len(told) == 1 and "t/kyo-0.md" in told[0][1]
        assert TOKEN not in told[0][1]
        sync._save_state(a.db, told_at="2026-01-01T00:00:00Z")
        sync._tell(a.db, "tell")
        assert len(told) == 2
        a.edit("kyo-0", "Fixed.\n")
        a.sync()
        sync._tell(a.db, "tell")
        assert len(told) == 2 and "told" not in sync._load_state(a.db)

    def test_an_alert_that_failed_is_sent_again(self, pair):
        a, _ = pair
        sync._save_state(a.db, blocked=True, error="x")
        sync._tell(a.db, "no-such-program-kyo")
        assert "told" not in sync._load_state(a.db)


class TestARemoteTheUserAdded:
    def start(self, device, remote):
        device.add("kyo-a")
        history.init(store.history_repository(device.db), device.bundle)
        device.git("remote", "add", "origin", remote)

    def test_setup_uses_it(self, new, remote):
        a = new("a")
        self.start(a, remote)
        assert remote in sync.offer(a.db)
        a.git("push", "-q", "origin", "HEAD:refs/heads/main")  # by hand, before
        a.edit("kyo-a", "Newer.\n")
        result = sync.setup(None, "a", a.db)
        assert result["remote"] == remote and result["pushed"]
        assert sync.own_remotes(a.db) == {"origin": remote}  # left as it was
        assert sync.offer(a.db) == ""

    def test_setup_without_one_asks(self, new):
        a = new("a")
        a.add("kyo-a")
        with pytest.raises(sync.SyncError, match="which remote"):
            sync.setup(None, "a", a.db)


async def test_history_init_offers_to_push(capsys):
    store.save_concept({"id": "kyo-a", "type": "t", "title": "A"}, "x\n", create=True)
    assert await cli_run(["history", "init"]) == 0
    assert "kyo-cli sync setup URL" in json.loads(capsys.readouterr().out)["next"]


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM to catch")
def test_the_run_command_ends_cleanly_on_sigterm(pair):
    a, _ = pair
    env = {**os.environ, "KYO_DB_PATH": str(a.db), "KYO_BUNDLE_DIR": str(a.bundle)}
    process = subprocess.Popen(
        [sys.executable, "-m", "kyo_mcp.cli", "sync", "run", "--pull-every", "0"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    before = sync._load_state(a.db).get("tried")
    sync._save_state(a.db, tried="2026-01-01T00:00:00Z")
    TestRun().until(lambda: sync._load_state(a.db)["tried"] > "2026-01-02")
    assert before
    process.terminate()
    out, _ = process.communicate(timeout=20)
    assert process.returncode == 0 and json.loads(out) == {"stopped": True}


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM to catch")
def test_a_stop_signal_never_waits_for_a_lock_its_own_thread_holds():
    """Two signals at once used to hang `sync run` now and then. Holding the
    event's lock while they arrive makes that certain, not a matter of luck."""
    code = """
import os, signal
from kyo_mcp.cli import _stop_on_signal
stopped = _stop_on_signal()
with stopped._cond:
    os.kill(os.getpid(), signal.SIGTERM)
    os.kill(os.getpid(), signal.SIGTERM)
print(stopped.wait(10))
"""
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30
    )
    assert done.stdout == "True\n", done.stderr


def test_restore_deleted_note_on_another_device(pair):
    from kyo_mcp.recovery import recover

    a, b = pair
    rev = a.git("rev-parse", "HEAD").strip()
    original = a.body("kyo-0")
    store.delete_concept("kyo-0", db_path=a.db)
    a.sync()
    b.sync()
    preview = recover("kyo-0", rev, db_path=b.db)
    assert preview["action"] == "recreate"
    recover("kyo-0", rev, apply=preview["preview"], db_path=b.db)
    b.sync()
    a.sync()
    assert a.body("kyo-0") == original


def test_preview_isolated_and_checks_remote(pair):
    a, b = pair
    store.move_concept("kyo-0", "moved/note", db_path=b.db)
    b.add("extra")
    b.sync()
    a.edit("kyo-1", "Local edit")
    files = a.files()
    refs = a.git("show-ref")
    index = a.db.read_bytes()
    other = b.git("ls-remote", sync.REMOTE)
    preview = sync.preview(a.db)
    assert preview["local"]["moved"]["kyo-0"][1] == "moved/note"
    assert preview["local"]["added"] == ["extra"]
    assert preview["remote"]["edited"] == ["kyo-1"]
    assert files == a.files() and refs == a.git("show-ref")
    assert index == a.db.read_bytes()
    assert other == b.git("ls-remote", sync.REMOTE)
    b.add("later")
    b.sync()
    with pytest.raises(sync.SyncBlocked, match="Preview again"):
        a.sync(expected=preview["preview"])
    assert files == a.files()
    a.sync(expected=sync.preview(a.db)["preview"])
    assert a.body("later")


def test_preview_join_does_not_initialize(new, remote):
    a, b = new("a"), new("b")
    a.add("one")
    sync.setup(remote, "first", a.db)
    result = sync.preview(b.db, url=remote)
    assert result["local"]["added"] == ["one"]
    assert not b.bundle.exists() and not b.db.exists()
    assert not store.history_repository(b.db).exists()
    sync.join(remote, "second", b.db, expected=result["preview"])
    assert b.body("one")


def test_resolve_one_conflict_at_a_time(pair):
    from kyo_mcp.conflicts import resolve

    a, b = pair
    a.edit("kyo-0", "Left.\n", description="First", at="2026-01-01")
    b.edit("kyo-0", "Right.\n", description="Second", at="2026-02-01")
    a.sync()
    assert sync.preview(b.db)["conflicts"] == ["kyo-0"]
    b.sync()
    listing = resolve("kyo-0", db_path=b.db)
    assert len(listing["conflicts"]) == 2
    body = next(e for e in listing["conflicts"] if e["field"] == "body")
    assert body["diff"] and body["written"]
    answer = resolve(
        "kyo-0",
        body["number"],
        choice="other",
        revision=listing["revision"],
        db_path=b.db,
    )
    assert answer["remaining"] == 1 and b.body("kyo-0") == "Left.\n"
    with pytest.raises(ValueError, match="Revision conflict"):
        resolve("kyo-0", 1, choice="kept", revision=listing["revision"], db_path=b.db)
    settle(a, b)
    assert lint_catalogue(checks=["conflicts"], db_path=a.db)["findings"] == 1
    pending = resolve("kyo-0", db_path=a.db)
    assert pending["conflicts"][0]["field"] == "description"
    resolve("kyo-0", 1, edit="Combined", revision=pending["revision"], db_path=a.db)
    settle(a, b)
    assert not resolve("kyo-0", db_path=b.db)["conflicts"]
    assert db.get_concept_by_id("kyo-0", db_path=b.db)["description"] == "Combined"


def test_a_move_merged_with_an_edit_keeps_other_reviews(pair):
    from kyo_mcp.review import review_queue

    a, b = pair
    a.add("linker", "See [it](kyo-0.md).\n")
    store.verify_concept("linker", {"by": "x", "at": "2026-01-01"}, a.db)
    settle(a, b)
    store.move_concept("kyo-0", "moved/zero", db_path=a.db)
    b.edit("linker", tags=["b"])
    settle(a, b)
    for device in (a, b):
        assert "moved/zero.md" in device.body("linker")
        assert "linker" not in [r["id"] for r in review_queue(device.db)]


def test_apply_finishes_after_losing_the_race(pair, monkeypatch):
    a, b = pair
    b.edit("kyo-1", "From b.\n")
    b.sync()
    a.edit("kyo-0", "From a.\n")
    b.edit("kyo-2", "Later b.\n")
    token = sync.preview(a.db)["preview"]
    real, raced = sync._Repo.network, []

    def network(self, *args):
        if args[0] == "push" and self.db_path == a.db and not raced:
            raced.append(1)
            b.sync()
        return real(self, *args)

    monkeypatch.setattr(sync._Repo, "network", network)
    assert a.sync(expected=token)["pushed"] and raced
    monkeypatch.undo()
    settle(a, b)
    assert a.body("kyo-1") == "From b.\n" and a.body("kyo-2") == "Later b.\n"


def test_apply_stops_if_the_race_was_lost_before_any_change(pair, monkeypatch):
    a, b = pair
    a.edit("kyo-0", "From a.\n")
    b.edit("kyo-1", "From b.\n")
    token = sync.preview(a.db)["preview"]
    files = a.files()
    real, raced = sync._Repo.network, []

    def network(self, *args):
        if args[0] == "push" and self.db_path == a.db and not raced:
            raced.append(1)
            b.sync()
        return real(self, *args)

    monkeypatch.setattr(sync._Repo, "network", network)
    with pytest.raises(sync.SyncBlocked, match="Preview again"):
        a.sync(expected=token)
    assert raced and a.files() == files


def test_preview_uses_the_connection_settings_of_the_history(pair, monkeypatch):
    a, _ = pair
    settings = {
        "core.sshCommand": 'ssh -i "C:\\keys\\my key" # x',
        "http.https://git.test/a.b.extraHeader": "X-Test: 1",
        "url.ssh://git@git.test/.insteadOf": "work:",
        "credential.helper": "",
        "remote.other.url": "ignored",
    }
    for key, value in settings.items():
        a.git("config", key, value)
    seen = {}
    real = sync._Repo.network

    def network(self, *args):
        for key in settings:
            done = history.git(self.path, self.bundle, "config", "--local", key)
            seen[key] = None if done.returncode else done.stdout.decode()[:-1]
        return real(self, *args)

    monkeypatch.setattr(sync._Repo, "network", network)
    sync.preview(a.db)
    assert seen == {**settings, "remote.other.url": None}


@pytest.mark.parametrize(
    "options, expected",
    [
        ({"choice": "other"}, "Right.\n\nMid.\n\nLeft."),
        ({"edit": "Both."}, "Right.\n\nMid.\n\nBoth."),
    ],
)
def test_resolve_a_conflict_in_a_last_line_without_a_newline(pair, options, expected):
    from kyo_mcp.conflicts import resolve

    a, b = pair
    start = "Right.\n\nMid.\n\n"
    a.edit("kyo-0", f"{start}Base.")
    settle(a, b)
    a.edit("kyo-0", f"{start}Left.", at="2026-01-01")
    b.edit("kyo-0", f"{start}Newer.", at="2026-02-01")
    a.sync()
    b.sync()
    listing = resolve("kyo-0", db_path=b.db)
    number = next(e["number"] for e in listing["conflicts"] if e["field"] == "body")
    resolve("kyo-0", number, revision=listing["revision"], db_path=b.db, **options)
    assert b.body("kyo-0").rstrip("\n") == expected


def test_an_edited_passage_stays_a_line_of_its_own(pair):
    from kyo_mcp.conflicts import resolve

    a, b = pair
    a.edit("kyo-0", "Left.\n\nTwo 0.\n", at="2026-01-01")
    b.edit("kyo-0", "Right.\n\nTwo 0.\n", at="2026-02-01")
    a.sync()
    b.sync()
    listing = resolve("kyo-0", db_path=b.db)
    number = next(e["number"] for e in listing["conflicts"] if e["field"] == "body")
    resolve("kyo-0", number, edit="Both.", revision=listing["revision"], db_path=b.db)
    assert b.body("kyo-0") == "Both.\n\nTwo 0.\n"


def test_catching_up_counts_both_devices_changes_once(pair):
    from kyo_mcp.changes import changes_since

    a, b = pair
    a.edit("kyo-0", "One, a.\n\nTwo 0.\n")
    b.edit("kyo-0", "One 0.\n\nTwo, b.\n")
    a.edit("kyo-1", "Only a.\n")
    store.delete_concept("kyo-2", db_path=a.db)
    b.add("kyo-new", "New.\n")
    settle(a, b)
    expected = {
        "kyo-0": ["edited"],
        "kyo-1": ["edited"],
        "kyo-2": ["deleted"],
        "kyo-new": ["created"],
    }
    for device in (a, b):
        found = {
            c["id"]: c for c in changes_since(limit=50, db_path=device.db)["concepts"]
        }
        assert {i: c["changes"] for i, c in found.items()} == expected
        assert len(found["kyo-1"]["commits"]) == 1
        # Each side's edit, and the merge that holds both.
        assert len(found["kyo-0"]["commits"]) == 3


class TestRefused:
    def test_setup_and_join_give_the_reason(self, new, remote):
        a = new("a")
        a.add("kyo-a")
        sync.refuse("Resilio syncs\nthese", a.db)
        for attempt in (
            lambda: sync.setup(remote, "a", a.db),
            lambda: sync.setup(None, "a", a.db),
            lambda: sync.join(remote, "a", a.db),
        ):
            with pytest.raises(sync.SyncError, match="Resilio syncs these"):
                attempt()
        assert not sync.configured(a.db) and sync.offer(a.db) == ""
        assert sync.status(a.db)["refused"] == "Resilio syncs these"
        assert sync.allow(a.db)["was_refused"]
        assert sync.setup(remote, "a", a.db)["pushed"]

    def test_it_needs_a_reason_and_a_device_that_does_not_sync(self, pair, new):
        with pytest.raises(sync.SyncError, match="reason"):
            sync.refuse(" ", new("c").db)
        with pytest.raises(sync.SyncError, match="sync stop"):
            sync.refuse("why", pair[0].db)


def test_an_outdated_service_is_told_to_the_user(pair, monkeypatch):
    a, _ = pair
    told = []
    monkeypatch.setattr(subprocess, "run", lambda command, **_: told.append(command))
    store.version_record(a.db).write_text("999.0.0\n")
    sync._tell(a.db, "tell")
    sync._tell(a.db, "tell")
    assert len(told) == 1 and "999.0.0" in told[0][2]
