"""What a refresh, a search and a move read, counted on a small made-up
catalogue (scripts/benchmark.py). Counts, never times, so no slow machine
fails this."""

import importlib.util
from pathlib import Path

import pytest
from kyo_mcp import database as db
from kyo_mcp import store

SCRIPT = Path(__file__).parent.parent / "scripts/benchmark.py"
NOTES = 60


@pytest.fixture(scope="module")
def benchmark():
    spec = importlib.util.spec_from_file_location("kyo_benchmark", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def counter(benchmark):
    benchmark.make_bundle(store.bundle_dir(), NOTES)
    counter = benchmark.Counter()
    yield counter
    db.get_connection().set_trace_callback(None)


def reads(result):
    return result["files"], result["bodies"]


def test_only_what_changed_is_read(benchmark, counter):
    rebuilt = counter.measure(benchmark._refresh)
    assert rebuilt["files"] == NOTES  # each once
    assert len(db.query_catalog()) == NOTES

    assert reads(counter.measure(benchmark._refresh)) == (0, 0)
    assert reads(counter.measure(lambda: benchmark._search("release"))) == (0, 0)

    benchmark._edit()
    assert reads(counter.measure(benchmark._refresh)) == (1, 1)
    assert reads(counter.measure(benchmark._refresh)) == (0, 0)


def test_a_move_reads_the_notes_that_link_there_not_the_catalogue(benchmark, counter):
    store.refresh()
    backlinks = {
        link["source_id"] for link in db.get_links(benchmark.HUB, direction="in")
    }
    assert len(backlinks) == 6  # every tenth note, and note 1
    moved = counter.measure(lambda: store.move_concept(benchmark.HUB, "moved/hub"))
    # Each is read to check it before the move starts, again right before
    # it's replaced, and once more to index it.
    assert moved["files"] == 3 * (len(backlinks) + 1)
    assert moved["bodies"] == 3  # however many notes link there
    assert reads(counter.measure(benchmark._refresh)) == (0, 0)


def test_the_counter_notices_a_read(counter):
    """Guards the guard: a count of 0 must mean nothing was read."""
    store.refresh()
    file = store.concept_file("lesson/note-2")
    assert reads(counter.measure(file.read_bytes)) == (1, 0)
    assert reads(counter.measure(lambda: db.get_concept_by_id("kyo-000002")))[1] == 1
