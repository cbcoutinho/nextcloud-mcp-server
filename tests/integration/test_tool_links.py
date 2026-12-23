"""Tool responses carry a usable link back to the content in Nextcloud.

The unit tests pin the URL builders against hand-built models. What they cannot
show is that the real tools reach them with real values — the ids the links are
built from (a note's id, a file's ``file_id``, a card's id) come from live
Nextcloud responses. So this drives the actual MCP tools and asserts a link comes
back that a browser could open.
"""

import json
import uuid
from urllib.parse import urlparse

import pytest

pytestmark = pytest.mark.integration


def _payload(result) -> dict:
    """Parsed JSON body of an MCP tool result."""
    assert result.is_error is False, f"tool call failed: {result.content}"
    return json.loads(result.content[0].text)


def _assert_openable(url: str | None, expected_path: str) -> None:
    """A link is only useful if a browser can follow it."""
    assert url is not None, "expected a link, got None"
    parsed = urlparse(url)
    assert parsed.scheme in ("http", "https"), f"not browser-openable: {url}"
    assert parsed.netloc, f"no host in: {url}"
    assert parsed.path.endswith(expected_path), (
        f"{url} does not end with {expected_path}"
    )


async def test_note_search_results_link_back_to_each_note(
    nc_mcp_client, temporary_note
):
    """The high-traffic case: every row of a list response is individually linked."""
    note_id = temporary_note["id"]

    result = await nc_mcp_client.call_tool(
        "nc_notes_search_notes", {"query": temporary_note["title"]}
    )
    payload = _payload(result)

    match = next((r for r in payload["results"] if r["id"] == note_id), None)
    assert match is not None, f"note {note_id} not in results"
    _assert_openable(match["url"], f"/apps/notes/note/{note_id}")


async def test_getting_a_single_note_links_to_it(nc_mcp_client, temporary_note):
    note_id = temporary_note["id"]

    payload = _payload(
        await nc_mcp_client.call_tool("nc_notes_get_note", {"note_id": note_id})
    )

    _assert_openable(payload["url"], f"/apps/notes/note/{note_id}")


async def test_creating_a_note_returns_a_link_to_the_new_note(nc_mcp_client):
    """An agent that just created something should be able to point the user at it."""
    unique = uuid.uuid4().hex[:8]
    created = _payload(
        await nc_mcp_client.call_tool(
            "nc_notes_create_note",
            {
                "title": f"Link test {unique}",
                "content": "Created to check the response carries a link.",
                "category": "LinkTest",
            },
        )
    )

    try:
        _assert_openable(created["url"], f"/apps/notes/note/{created['id']}")
    finally:
        await nc_mcp_client.call_tool(
            "nc_notes_delete_note", {"note_id": created["id"]}
        )


async def test_directory_listing_links_files_by_their_file_id(
    nc_mcp_client, temporary_note
):
    """WebDAV links use the /f/{file_id} permalink, so file_id must survive."""
    payload = _payload(
        await nc_mcp_client.call_tool("nc_webdav_list_directory", {"path": ""})
    )

    linkable = [f for f in payload["files"] if f.get("file_id") is not None]
    assert linkable, "no entry carried a file_id, cannot exercise the link"
    for entry in linkable:
        _assert_openable(entry["url"], f"/f/{entry['file_id']}")


async def test_file_link_opens_the_file_not_just_its_folder(
    nc_mcp_client, nc_client, temporary_note
):
    """The /f/ permalink must land on the file itself, opened in the viewer.

    Nextcloud's ViewController.redirectToFile adds ``openfile=true`` for a file
    and omits it for a folder, so the link we emit needs no query parameters of
    its own. This pins that behaviour: if a future Nextcloud stopped opening the
    file, the link would silently degrade to "here is the folder it lives in"
    and nothing else would notice.
    """
    payload = _payload(
        await nc_mcp_client.call_tool("nc_webdav_list_directory", {"path": ""})
    )
    a_file = next(
        (
            f
            for f in payload["files"]
            if not f["is_directory"] and f.get("file_id") is not None
        ),
        None,
    )
    if a_file is None:
        pytest.skip("no file with a file_id in the home directory")

    # Follow the permalink without redirects to read where it points.
    response = await nc_client._client.get(
        f"/index.php/f/{a_file['file_id']}", follow_redirects=False
    )
    assert response.status_code in (301, 302, 303, 307, 308), (
        f"expected a redirect from the permalink, got {response.status_code}"
    )
    location = response.headers["location"]
    assert "openfile=true" in location, (
        f"permalink no longer opens the file itself: {location}"
    )


async def test_board_overview_links_every_card(nc_mcp_client, nc_client):
    """Cards nested two levels down (board -> stacks -> cards) are each linked."""
    boards = await nc_client.deck.get_boards()
    if not boards:
        pytest.skip("No Deck board available")
    board = boards[0]

    payload = _payload(
        await nc_mcp_client.call_tool("deck_get_board_overview", {"board_id": board.id})
    )

    cards = [card for stack in payload["stacks"] for card in stack["cards"]]
    if not cards:
        pytest.skip("Board has no cards to link")

    for card in cards:
        _assert_openable(card["url"], f"/apps/deck/card/{card['id']}")


async def test_created_card_is_linked_and_no_longer_echoes_its_description(
    nc_mcp_client, nc_client
):
    """Covers both halves of this change on one call."""
    boards = await nc_client.deck.get_boards()
    if not boards:
        pytest.skip("No Deck board available")
    board = boards[0]
    stacks = await nc_client.deck.get_stacks(board.id)
    if not stacks:
        pytest.skip("Board has no stack to create a card in")
    stack = stacks[0]

    unique = uuid.uuid4().hex[:8]
    created = _payload(
        await nc_mcp_client.call_tool(
            "deck_create_card",
            {
                "board_id": board.id,
                "stack_id": stack.id,
                "title": f"Link test {unique}",
                "description": "A description the caller already knows.",
            },
        )
    )

    try:
        _assert_openable(created["url"], f"/apps/deck/card/{created['id']}")
        # The link goes through Deck's redirect route, so pin where it lands:
        # the server-built card route, never a doubled /apps/deck/index.php/...
        # path. Requested by path, because the browser base URL the link is built
        # from need not be reachable from the test runner.
        response = await nc_client._client.request(
            "GET", urlparse(created["url"]).path, follow_redirects=False
        )
        assert response.is_redirect, f"expected a redirect, got {response.status_code}"
        location = urlparse(response.headers["location"]).path
        assert location.endswith(f"/apps/deck/board/{board.id}/card/{created['id']}")
        assert "/apps/deck/index.php" not in location
        assert "description" not in created, (
            "create responses should not echo the description back"
        )
    finally:
        await nc_mcp_client.call_tool(
            "deck_delete_card",
            {
                "board_id": board.id,
                "stack_id": stack.id,
                "card_id": created["id"],
            },
        )


# --- app routes follow the instance's pretty-URL setting ----------------------
#
# Notes and Collectives read the path with their own frontend router, which
# expects /index.php exactly when the instance does not serve pretty URLs. Both
# forms answer 200, and the wrong one then opens the wrong note or nothing, so
# only the link's path can catch it.


async def _app_prefix(nc_client) -> str:
    """The prefix app links must carry on this instance."""
    payload = await nc_client.capabilities()
    core = payload["ocs"]["data"]["capabilities"].get("core", {})
    return "" if core.get("mod-rewrite-working") is True else "/index.php"


def _assert_app_link(url: str | None, route: str, prefix: str) -> None:
    _assert_openable(url, prefix + route)
    path = urlparse(url).path
    if prefix:
        assert f"/index.php{route}" in path, f"{url} lacks /index.php"
    else:
        assert "/index.php" not in path, f"{url} keeps /index.php on pretty URLs"


async def test_note_link_matches_the_instance_url_form(
    nc_mcp_client, nc_client, temporary_note
):
    prefix = await _app_prefix(nc_client)
    note_id = temporary_note["id"]

    payload = _payload(
        await nc_mcp_client.call_tool("nc_notes_get_note", {"note_id": note_id})
    )

    _assert_app_link(payload["url"], f"/apps/notes/note/{note_id}", prefix)


async def test_collectives_links_match_the_instance_url_form(nc_mcp_client, nc_client):
    """Create, list, get and search responses each link by id."""
    prefix = await _app_prefix(nc_client)
    unique = uuid.uuid4().hex[:8]
    created = _payload(
        await nc_mcp_client.call_tool(
            "collectives_create_collective", {"name": f"Link test {unique}"}
        )
    )
    cid = created["id"]
    try:
        collective_route = f"/apps/collectives/c-{cid}"
        _assert_app_link(created["url"], collective_route, prefix)

        listed = _payload(
            await nc_mcp_client.call_tool("collectives_get_collectives", {})
        )
        mine = next(c for c in listed["collectives"] if c["id"] == cid)
        _assert_app_link(mine["url"], collective_route, prefix)

        pages = _payload(
            await nc_mcp_client.call_tool(
                "collectives_get_pages", {"collective_id": cid}
            )
        )
        landing = next(p for p in pages["pages"] if p["parentId"] == 0)
        landing_route = f"{collective_route}/p-{landing['id']}"
        _assert_app_link(landing["url"], landing_route, prefix)

        page = _payload(
            await nc_mcp_client.call_tool(
                "collectives_get_page",
                {"collective_id": cid, "page_id": landing["id"]},
            )
        )
        _assert_app_link(page["page"]["url"], landing_route, prefix)

        sub = _payload(
            await nc_mcp_client.call_tool(
                "collectives_create_page",
                {"collective_id": cid, "parent_id": landing["id"], "title": "Sub"},
            )
        )
        _assert_app_link(sub["url"], f"{collective_route}/p-{sub['id']}", prefix)

        found = _payload(
            await nc_mcp_client.call_tool(
                "collectives_search_pages", {"collective_id": cid, "query": "Sub"}
            )
        )
        # The search index may lag behind the new page; check whatever it found.
        for result in found["results"]:
            _assert_app_link(
                result["url"], f"{collective_route}/p-{result['id']}", prefix
            )
    finally:
        await nc_mcp_client.call_tool(
            "collectives_trash_collective", {"collective_id": cid}
        )
        await nc_mcp_client.call_tool(
            "collectives_delete_collective", {"collective_id": cid}
        )
