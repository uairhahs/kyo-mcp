"""Read local configuration without opening the index or starting a sync."""

import os
import shutil
from typing import Any

from kyo_mcp import database as db
from kyo_mcp import store, sync
from kyo_mcp.common import VERSION, parse_instant

HISTORY_OFF = (
    "This device keeps no history, so history log, show and restore and the "
    "diff in review don't work here. kyo-cli history init starts one. It needs "
    "git, but not sync, and records changes from then on."
)


def diagnose() -> dict[str, Any]:
    index = db.default_db_path().expanduser().resolve()
    bundle = store.bundle_dir()
    repo = store.history_repository()
    source = next(
        (name for name in ("KYO_DB_PATH", "KYO_DATA_DIR") if os.environ.get(name)),
        "platform data directory",
    )
    if db.DB_PATH is not None:
        source = "DB_PATH override"
    problems: list[dict[str, str]] = []

    def fault(code: str, action: str) -> None:
        problems.append({"code": code, "next": action})

    if store.move_journal().exists():
        fault("pending_move", "Run kyo-cli refresh to resume the interrupted move.")
    record = store._root_record(None)
    if record.exists():
        try:
            recorded = record.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            fault("record_unreadable", "Check access to the index's bundle-root file.")
        else:
            if recorded and recorded != str(bundle):
                fault(
                    "wrong_bundle",
                    "Check KYO_BUNDLE_DIR against the bundle-root file beside the index.",
                )
    if not bundle.is_dir():
        fault(
            "missing_bundle",
            "Check the mount and KYO_BUNDLE_DIR before running refresh.",
        )
    elif index.is_file() and not any(bundle.iterdir()):
        fault(
            "empty_bundle",
            "Verify the mount and wait for the bundle to finish syncing.",
        )
    if not index.is_file():
        fault("missing_index", "After confirming the bundle path, run kyo-cli refresh.")
    if repo.exists():
        if not (repo / "HEAD").is_file():
            fault(
                "invalid_history",
                "Check the local history directory and its HEAD file.",
            )
        if not shutil.which("git"):
            fault("missing_git", "Install Git to use history and sync.")
    enabled = sync.configured()
    # Never echo remote URLs, device labels, free-form errors or warnings.
    state = sync._load_state(None) if enabled else {}
    if state.get("blocked"):
        fault("sync_blocked", "Inspect kyo-cli sync status privately before retrying.")
    elif state.get("error"):
        fault(
            "sync_failed", "Check network availability and retry with kyo-cli sync now."
        )
    if store.outdated():
        fault(
            "outdated_kyo",
            "A newer Kyo has used this catalogue. Upgrade this one, and restart "
            "servers that are still running an older version.",
        )
    refused = sync.refusal()
    last = parse_instant(state.get("synced"))
    return {
        "ok": not problems,
        "version": {"running": VERSION, "newest_used": store.newest_version()},
        "problems": problems,
        "index": {"path": str(index), "source": source, "exists": index.is_file()},
        "bundle": {
            "path": str(bundle),
            "exists": bundle.is_dir(),
            "source": (
                "KYO_BUNDLE_DIR" if os.environ.get("KYO_BUNDLE_DIR") else "beside index"
            ),
        },
        "history": {
            "path": str(repo),
            "source": "beside index",
            "enabled": repo.is_dir(),
            # Optional, so its absence isn't one of the problems.
            "next": None if repo.is_dir() else HISTORY_OFF,
        },
        "sync": {
            "configured": enabled,
            "refused": refused is not None,
            "refused_reason": refused,
            "source": "local history",
            "automatic": enabled and sync.automatic(),
            "automatic_source": (
                "KYO_SYNC_AUTO" if "KYO_SYNC_AUTO" in os.environ else "default"
            ),
            "last_synced": last.isoformat() if last else None,
        },
    }
