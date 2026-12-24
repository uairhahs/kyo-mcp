"""Reading part of a large node, and changing part of a body."""

import pytest
from kyo_mcp.bundle_format import body_sections
from kyo_mcp.database import get_concept_by_id
from kyo_mcp.mcp_server import (
    create_kyo_node,
    get_kyo_node,
    search_knowledge,
    update_kyo_node,
)
from mcp.server.mcpserver.exceptions import ToolError

FILLER = "Nothing of note here.\n" * 100
BODY = f"""# Backups

The intro.

## Root cause

The gasket was worn.

### Evidence

Photos of the gasket and flange.

## Fix

```sh
# Not a heading
```

Replace the gasket yearly.

## History

{FILLER}"""


async def make(body=BODY):
    text = await create_kyo_node(title="Backups", description="About them", body=body)
    return text.split("Node created successfully: ")[1].split(" ")[0]


def headings(body):
    return [s.heading for s in body_sections(body)[1]]


def test_sections_cover_the_body():
    intro, sections = body_sections(BODY)
    assert [s.heading for s in sections] == ["Root cause", "Evidence", "Fix", "History"]
    assert BODY[:intro].endswith("The intro.\n\n")
    assert BODY[:intro] + "".join(BODY[s.start : s.own_end] for s in sections) == BODY
    assert "Photos" in BODY[sections[0].start : sections[0].end]


def test_section_edge_cases():
    assert body_sections("") == (0, [])
    assert body_sections("no headings\n") == (12, [])
    assert headings("# A\n\n# B\n") == ["A", "B"]  # two titles are two sections
    assert headings("## A ##\r\n\r\n#tag\r\n") == ["A"]
    assert headings("~~~\n## no\n```\n## no\n~~~\n## yes\n") == ["yes"]
    assert headings("````\n```\n## no\n````\n## yes\n") == ["yes"]


async def test_search_names_the_matching_sections_of_a_large_node():
    await make(BODY + FILLER)
    out = await search_knowledge(search_term="gasket flange")
    assert "matches in sections: Evidence; Root cause; Fix" in out
    assert "\x01" not in out and "\x02" not in out


async def test_a_match_in_a_heading_is_named_cleanly():
    await make(BODY + FILLER)
    out = await search_knowledge(search_term="cause")
    assert "matches in sections: Root cause\n" in out


async def test_search_says_nothing_about_size_for_a_small_node():
    await make("# Backups\n\n## Fix\n\nReplace the gasket.\n")
    assert "Size:" not in await search_knowledge(search_term="gasket")


async def test_read_some_sections():
    node = await make()
    out = await get_kyo_node(node, sections=["## root  CAUSE"])
    assert "The intro." in out and "Photos of the gasket" in out
    assert "Replace the gasket" not in out and "Nothing of note" not in out
    assert "Left out: Fix; History" in out
    assert "Description: About them" in out and "Trust: Unverified" in out


async def test_nested_sections_are_not_repeated():
    out = await get_kyo_node(await make(), sections=["Evidence", "Root cause"])
    assert out.count("Photos of the gasket") == 1


async def test_no_sections_lists_headings_and_all_is_not_partial():
    node = await make()
    out = await get_kyo_node(node, sections=[])
    assert "Left out: Root cause; Evidence; Fix; History" in out
    out = await get_kyo_node(node, sections=["Root cause", "Fix", "History"])
    assert "PARTIAL" not in out and BODY in out


async def test_unknown_section_lists_what_there_is():
    node = await make()
    with pytest.raises(ToolError, match="Sections: Root cause; Evidence"):
        await get_kyo_node(node, sections=["Causes"])
    with pytest.raises(ToolError, match="markdown"):
        await get_kyo_node(node, format="turtle", sections=["Fix"])


async def test_whole_read_is_unchanged():
    out = await get_kyo_node(await make())
    assert out.startswith("---\n") and BODY in out


async def test_change_part_of_a_body():
    node = await make()
    before = get_concept_by_id(node)
    await update_kyo_node(node, old_text="gasket yearly", new_text="gasket monthly")
    after = get_concept_by_id(node)
    assert after["body_text"] == BODY.replace("gasket yearly", "gasket monthly")
    assert after["title"] == before["title"]
    await update_kyo_node(node, old_text="The intro.\n\n", new_text="")
    assert "The intro" not in get_concept_by_id(node)["body_text"]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"old_text": "absent", "new_text": "x"}, "isn't in the body"),
        ({"old_text": "gasket", "new_text": "x"}, "more than once"),
        ({"old_text": "The intro."}, "together"),
        ({"new_text": "x"}, "together"),
        ({"old_text": "", "new_text": "x"}, "non-empty"),
        ({"old_text": "Fix", "new_text": "Fix"}, "differ"),
        ({"old_text": "a", "new_text": "b", "body": "c"}, "not both"),
    ],
)
async def test_a_bad_partial_change_changes_nothing(args, message):
    node = await make()
    with pytest.raises(ToolError, match=message):
        await update_kyo_node(node, title="New", **args)
    after = get_concept_by_id(node)
    assert after["body_text"] == BODY and after["title"] == "Backups"


async def test_stale_revision_rejects_overwrite():
    node = await make()
    revision = get_concept_by_id(node)["file_stamp"]["sha256"]
    for sections in (None, ["Fix"]):
        assert revision in await get_kyo_node(node, sections=sections)
    await update_kyo_node(node, tags=["first"], expected_revision=revision)
    with pytest.raises(ToolError, match="Revision conflict"):
        await update_kyo_node(node, body="second", expected_revision=revision)
    assert get_concept_by_id(node)["body_text"] == BODY
