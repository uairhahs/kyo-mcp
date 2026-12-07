"""The HTTP transports have no authentication, so binding anywhere but
loopback needs an explicit --allow-remote (kyo_mcp.mcp_server.main)."""

from unittest.mock import patch

import pytest
from kyo_mcp import mcp_server


def _run(*argv):
    with patch.object(mcp_server.mcp, "run") as run:
        mcp_server.main(list(argv))
    return run


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "203.0.113.10", "nas.example.org"])
def test_non_loopback_host_is_refused(host, capsys):
    with pytest.raises(SystemExit) as exit_:
        _run("--transport", "streamable-http", "--host", host)
    assert exit_.value.code == 2
    assert "--allow-remote" in capsys.readouterr().err


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.0.0.2", "localhost", "::1", "[::1]"]
)
def test_loopback_host_is_allowed(host):
    run = _run("--transport", "streamable-http", "--host", host)
    run.assert_called_once_with(transport="streamable-http", host=host, port=8000)


def test_allow_remote_binds_and_warns(caplog):
    run = _run("--transport", "sse", "--host", "0.0.0.0", "--allow-remote")
    run.assert_called_once_with(transport="sse", host="0.0.0.0", port=8000)
    assert "no authentication" in caplog.text


def test_stdio_ignores_host():
    run = _run("--host", "0.0.0.0")
    run.assert_called_once_with(transport="stdio")
