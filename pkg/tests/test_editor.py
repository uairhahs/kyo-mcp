"""`kyo-cli edit`, with small Python scripts standing in for the editor."""

import json
import shlex
import sys

import pytest
from kyo_mcp import database as db
from kyo_mcp import store
from kyo_mcp.cli import run


@pytest.fixture
def note(tmp_path, monkeypatch):
    monkeypatch.setenv("KYO_BUNDLE_DIR", str(tmp_path / "my notes"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.delenv("VISUAL", raising=False)
    store.save_concept({"id": "a", "type": "concept", "title": "A"}, "old\n")
    return store.concept_file("concept/a")


@pytest.fixture
def editor(tmp_path, monkeypatch):
    def use(code: str) -> None:
        script = tmp_path / "an editor.py"
        script.write_text(
            f"import pathlib, sys\nfile = pathlib.Path(sys.argv[-1])\n{code}\n",
            encoding="utf-8",
        )
        quote = (lambda s: f'"{s}"') if sys.platform == "win32" else shlex.quote
        monkeypatch.setenv(
            "EDITOR", f"{quote(sys.executable)} {quote(str(script))} --wait"
        )

    return use


REPLACE = "file.write_bytes(file.read_bytes().replace(b'old', b'new'))"


async def edit(capsys, node_id="a"):
    code = await run(["edit", node_id])
    out, err = capsys.readouterr()
    return code, json.loads(out or err)


async def test_edit_opens_the_file_and_indexes_it(note, editor, capsys):
    editor("assert sys.argv[1] == '--wait'\n" + REPLACE)
    code, out = await edit(capsys)
    assert code == 0
    assert out == {"edited": True, "concept_id": "a", "file": str(note)}
    row = db.get_concept_by_id("a")
    assert row and row["body_text"] == "new\n"


async def test_closing_without_saving_changes_nothing(note, editor, capsys):
    before = note.read_bytes()
    editor("")
    code, out = await edit(capsys)
    assert code == 0 and out["edited"] is False
    assert note.read_bytes() == before


async def test_failed_editor_keeps_what_was_saved(note, editor, capsys):
    editor(REPLACE + "\nsys.exit(3)")
    code, out = await edit(capsys)
    assert code == 1 and "exit status 3" in out["error"]
    assert b"new" in note.read_bytes()


async def test_unreadable_result_is_kept_and_can_be_fixed(note, editor, capsys):
    good = note.read_bytes()
    editor("file.write_text('---\\ntype: [oops\\n---\\nmy draft\\n')")
    code, out = await edit(capsys)
    assert code == 1 and str(note) in out["error"]
    assert "my draft" in note.read_text(encoding="utf-8")
    row = db.get_concept_by_id("a")
    assert row and row["body_text"] == "old\n"

    editor("")  # still broken, though this time nothing changed
    assert (await edit(capsys))[0] == 1
    editor(f"file.write_bytes({good!r})")
    assert (await edit(capsys))[0] == 0


async def test_edit_needs_an_editor_a_note_and_a_terminal(note, monkeypatch, capsys):
    monkeypatch.delenv("EDITOR", raising=False)
    assert "Set $VISUAL or $EDITOR" in (await edit(capsys))[1]["error"]
    monkeypatch.setenv("EDITOR", "no-such-editor-here --wait")
    assert "isn't an installed program" in (await edit(capsys))[1]["error"]
    assert "not found" in (await edit(capsys, "nope"))[1]["error"]
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert "needs a terminal" in (await edit(capsys))[1]["error"]
