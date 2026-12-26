"""Small helpers shared by the MCP server and the CLI.

Kept free of heavy imports: the CLI is started once per pi tool call, and
importing the MCP SDK alone (via mcp_server) used to cost it ~0.65s.
"""

import datetime
import re
import uuid
from typing import Literal, Optional, Tuple

from kyo_mcp import __version__ as VERSION

# The actor stamped into `generated.by`. OKF §7: agents and tools use
# `<producer>/<version>`; `process:<id>` is reserved for automated processes.
GENERATOR = f"kyo-mcp/{VERSION}"


def release_number(version: str) -> Tuple[int, ...]:
    """A version's release number, to compare: (0, 3, 16). Empty if it has none."""
    found = re.match(r"\d+(\.\d+)*", version)
    return tuple(int(n) for n in found[0].split(".")) if found else ()


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_node_id() -> str:
    """Random, not sequential: ids derived from a node count collide when
    two processes create nodes against the same database."""
    return f"kyo-{uuid.uuid4().hex[:12]}"


# OKF §5: a timestamp is an RFC 3339 date-time with an offset, or a full
# date (the start of that day in UTC). No other form is valid.
_DATE_TIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})$"
)
_FULL_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_instant(value: object) -> Optional[datetime.datetime]:
    """The instant an OKF timestamp names (§5), or None if it isn't one of
    the two valid forms. A date-time without an offset is not valid."""
    if isinstance(value, datetime.datetime):  # a YAML-native timestamp
        return value if value.tzinfo else None
    if isinstance(value, datetime.date):
        value = value.isoformat()
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        if _FULL_DATE.match(text):
            return datetime.datetime.fromisoformat(f"{text}T00:00:00+00:00")
        if _DATE_TIME.match(text):
            return datetime.datetime.fromisoformat(text.upper().replace("Z", "+00:00"))
    except ValueError:  # 2026-02-30 and the like
        return None
    return None


Freshness = Literal["fresh", "stale", "malformed"]


def freshness(
    stale_after: object, now: Optional[datetime.datetime] = None
) -> Freshness:
    """OKF §5.5: stale once `now >= stale_after`. An absent or empty value
    means no review date, so fresh. A value that doesn't parse is never
    fresh: it is "malformed", which callers treat as stale."""
    if stale_after is None or stale_after == "":
        return "fresh"
    cutoff = parse_instant(stale_after)
    if cutoff is None:
        return "malformed"
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return "stale" if now >= cutoff else "fresh"


def is_stale(stale_after: object) -> bool:
    """True once `stale_after` has passed, or if it can't be parsed: a
    consumer must not treat a value it can't read as fresh (§5.5)."""
    return freshness(stale_after) != "fresh"
