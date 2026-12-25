"""Open a concept's file in the user's own editor."""

import os
import shlex
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any, Dict, List

from kyo_mcp import database as db
from kyo_mcp import store


def editor_command() -> List[str]:
    """$VISUAL, else $EDITOR, split into a program and its arguments. Kyo
    never picks an editor itself."""
    for name in ("VISUAL", "EDITOR"):
        value = os.environ.get(name, "").strip()
        if not value:
            continue
        if whole := shutil.which(value):  # a path with spaces, unquoted
            return [whole]
        try:
            words = shlex.split(value, posix=os.name != "nt")
        except ValueError as e:
            raise ValueError(f"${name} can't be read as a command: {e}") from e
        if os.name == "nt":  # non-POSIX splitting keeps the quotes
            words = [w.strip('"') for w in words]
        program = shutil.which(words[0]) if words else None
        if program is None:
            raise ValueError(f"${name} is {value!r}, which isn't an installed program")
        return [program, *words[1:]]
    raise ValueError("Set $VISUAL or $EDITOR to the editor to use")


def _run_editor(file: Path) -> int:
    """Run the editor on `file` and wait. Ctrl+C is the editor's to handle,
    so Kyo ignores it meanwhile, as git does. The handler is a function, not
    SIG_IGN, which the editor would inherit."""
    command = [*editor_command(), str(file)]
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        return subprocess.run(command, check=False).returncode
    finally:
        signal.signal(signal.SIGINT, previous)


def edit(node_id: str) -> Dict[str, Any]:
    """Open the concept's own file, then index what was saved. The file is
    never rewritten or restored here: whatever goes wrong, the user's text
    stays where they saved it. No lock is held while the editor is open."""
    row = db.get_concept_by_id(node_id)
    if not row:
        raise ValueError(f"Concept {node_id} not found")
    path = row["bundle_path"]
    file = store.concept_file(path)
    before = file.read_bytes()
    try:
        code = _run_editor(file)
    except OSError as e:
        raise ValueError(f"The editor could not be started: {e}") from e
    if code:
        raise ValueError(
            f"The editor failed (exit status {code}). Anything you saved is in {file}"
        )
    if not file.is_file():
        raise ValueError(f"{file} is gone, so the next refresh removes {node_id}")
    edited = file.read_bytes() != before
    report = store.refresh()
    for error in report["errors"]:
        if error["path"] == f"{path}.md":
            raise ValueError(
                f"Your text is kept in {file}, but Kyo can't read it yet: "
                f"{error['message']}. Run edit again to fix it"
            )
    warnings = [w["message"] for w in report["warnings"] if w["path"] == f"{path}.md"]
    current = db.find_concept_by_bundle_path(path) or row
    result = {"edited": edited, "concept_id": current["id"], "file": str(file)}
    return {**result, "warnings": warnings} if warnings else result
