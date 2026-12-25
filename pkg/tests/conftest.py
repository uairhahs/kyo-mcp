"""Shared test fixtures for Kyo MCP tests."""

import sys
from pathlib import Path

import pytest

# Ensure package is importable
pkg_dir = str(Path(__file__).parent.parent)
sys.path.insert(0, pkg_dir)


@pytest.fixture(autouse=True)
def setup_test_env(tmp_path, monkeypatch):
    """Each test gets a fresh database in its own tmpdir."""
    import kyo_mcp.database as db_mod

    db_mod.close_connections()
    monkeypatch.setattr(db_mod, "DB_PATH", None)
    monkeypatch.delenv("KYO_DATA_DIR", raising=False)
    # The store's bundle defaults to tmp_path/bundle, next to the test db;
    # never let a real KYO_BUNDLE_DIR leak into a test.
    monkeypatch.delenv("KYO_BUNDLE_DIR", raising=False)
    # Project tags depend on it; tests that need it set it themselves.
    monkeypatch.delenv("KYO_PROJECTS_DIR", raising=False)
    # No test starts a sync it didn't ask for.
    monkeypatch.setenv("KYO_SYNC_AUTO", "0")
    # Hindsight is opt-in. Most bridge tests mock its requests and need it
    # on; a real URL from the shell must never reach a test. Tests of the
    # Hindsight-less setup delete this.
    monkeypatch.setenv("HINDSIGHT_API_BASE_URL", "http://hindsight.test:8888")
    # Nothing answers at that URL; skip the one-off /health probe
    # (test_bridge tests probe_hindsight itself).
    import kyo_mcp.bridge as bridge_mod

    monkeypatch.setattr(
        bridge_mod, "_verified_hindsight_urls", {"http://hindsight.test:8888"}
    )
    monkeypatch.setenv("KYO_DB_PATH", str(tmp_path / "test_kyo_catalog.db"))
    yield tmp_path
    db_mod.close_connections()
