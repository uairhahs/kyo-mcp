import json

from kyo_mcp import store
from kyo_mcp.briefing import briefing
from kyo_mcp.cli import run
from kyo_mcp.mcp_server import get_project_briefing


def add(key, tag="alpha-app", **fields):
    store.save_concept(
        {"id": key, "type": "concept", "tags": [tag], "title": key, **fields},
        create=True,
    )


async def test_exact_tag_budget_and_parity(capsys):
    add("wrong", "beta-app", title="alpha-app")
    add("pref", "global")
    add("rule", type="decision", title="決定")
    add("large", description="x" * 500)
    add("old", stale_after="2000-01-01")
    text = briefing("alpha-app", 64)
    assert len(text) <= 64 and "決定" in text and text.endswith("Omitted: 2")
    assert "wrong" not in briefing("alpha-app") and "pref" not in briefing("alpha-app")
    assert "pref" in briefing("alpha-app", include_global=True)
    assert "stale" in briefing("alpha-app")
    assert text == await get_project_briefing("alpha-app", 64)
    assert await run(["briefing", "alpha-app", "--budget", "64"]) == 0
    assert json.loads(capsys.readouterr().out) == text


def test_briefing_follows_replacements_once():
    add("new")
    add("past", status="deprecated", superseded_by="/concept/new.md")
    assert briefing("alpha-app").splitlines() == [
        "new (concept, Unverified) new",
        "Omitted: 0",
    ]
