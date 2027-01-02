"""Built-in writes ask clients that opt in with nextcloud-mcp/confirm-writes.

Deck card #2925, ADR-043 §4. Every test runs the tools behind a real in-memory
``Client(server)`` (protocol 2026-07-28), so the ``Resolve``-d confirmation goes
through the SDK's input-required round trip, as it does for Astrolabe. The
Nextcloud client is a mock; "nothing written" means its write method was never
awaited.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp import types
from mcp.client import Client, advertise
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from nextcloud_mcp_server.errors import NextcloudMCPServer
from nextcloud_mcp_server.server import confirm_writes as cw
from nextcloud_mcp_server.server import deck as deck_mod
from nextcloud_mcp_server.server import notes as notes_mod

pytestmark = pytest.mark.unit

OPT_IN = advertise(cw.CONFIRM_WRITES_EXTENSION, {})

# The arguments each tool listed before this change (AC-2).
EXPECTED_ARGS = {
    "nc_notes_create_note": {"title", "content", "category"},
    "nc_notes_update_note": {"note_id", "etag", "title", "content", "category"},
    "nc_notes_append_content": {"note_id", "content"},
    "deck_create_card": {
        "board_id",
        "stack_id",
        "title",
        "type",
        "order",
        "description",
        "duedate",
        "startdate",
        "color",
    },
    "deck_update_card": {
        "board_id",
        "stack_id",
        "card_id",
        "title",
        "description",
        "type",
        "owner",
        "order",
        "duedate",
        "archived",
        "done",
        "startdate",
        "color",
    },
    "deck_create_card_comment": {"card_id", "message", "parent_id", "overflow"},
}

CALLS = {
    "nc_notes_create_note": (
        {"title": "Shopping", "content": "Milk and bread", "category": "Home"},
        ("notes", "create_note"),
    ),
    "nc_notes_update_note": (
        {
            "note_id": 7,
            "etag": "e1",
            "title": "Shopping list",
            "content": None,
            "category": None,
        },
        ("notes", "update"),
    ),
    "nc_notes_append_content": (
        {"note_id": 7, "content": "Eggs"},
        ("notes", "append_content"),
    ),
    "deck_create_card": (
        {"board_id": 1, "stack_id": 2, "title": "Book venue", "description": "Hall"},
        ("deck", "create_card"),
    ),
    "deck_update_card": (
        {"board_id": 1, "stack_id": 2, "card_id": 3, "title": "Book the venue"},
        ("deck", "update_card"),
    ),
    "deck_create_card_comment": (
        {"card_id": 3, "message": "Deposit paid"},
        ("deck", "create_comment"),
    ),
}

NOTE = {
    "id": 7,
    "title": "Shopping",
    "content": "Milk",
    "category": "Home",
    "etag": "e1",
    "modified": 1700000000,
    "favorite": False,
    "readonly": False,
}


def _nextcloud() -> MagicMock:
    nc = MagicMock()
    nc.notes.get_note = AsyncMock(return_value=dict(NOTE))
    nc.notes.create_note = AsyncMock(return_value=dict(NOTE, id=8))
    nc.notes.update = AsyncMock(return_value=dict(NOTE, title="Shopping list"))
    nc.notes.append_content = AsyncMock(return_value=dict(NOTE))
    nc.deck.get_board = AsyncMock(return_value=SimpleNamespace(title="Party"))
    nc.deck.get_stack = AsyncMock(return_value=SimpleNamespace(title="To do"))
    card = SimpleNamespace(id=3, title="Book venue", stackId=2, description=None)
    nc.deck.get_card = AsyncMock(return_value=card)
    nc.deck.get_card_by_id = AsyncMock(return_value=card)
    nc.deck.create_card = AsyncMock(return_value=card)
    nc.deck.update_card = AsyncMock(return_value=None)
    nc.deck.create_comment = AsyncMock(
        return_value={
            "id": 11,
            "objectId": 3,
            "message": "Deposit paid",
            "actorId": "admin",
            "actorType": "users",
            "actorDisplayName": "admin",
            "creationDateTime": "2026-01-01T00:00:00+00:00",
            "mentions": [],
        }
    )
    return nc


@pytest.fixture
def nc(mocker):
    client = _nextcloud()
    get = AsyncMock(return_value=client)
    mocker.patch.object(notes_mod, "get_client", get)
    mocker.patch.object(deck_mod, "get_client", get)
    # deck_create_card checks optional-field support first; not under test.
    mocker.patch.object(deck_mod, "_require_card_fields_supported", AsyncMock())
    # BasicAuth deployment: no token passes the scope checks.
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=MagicMock(
            enable_login_flow=False,
            enable_offline_access=False,
            oidc_resource_server_id=None,
        ),
    )
    return client


def _server() -> NextcloudMCPServer:
    mcp = NextcloudMCPServer("confirm-writes-test")
    notes_mod.configure_notes_tools(mcp)
    deck_mod.configure_deck_tools(mcp)
    cw.install_list_tools_marker(mcp)
    return mcp


class Asker:
    """An elicitation callback that records each question and answers it."""

    def __init__(self, action: str = "accept", confirm: bool = True):
        self.action, self.confirm, self.asked = action, confirm, []

    async def __call__(self, context, params):
        self.asked.append(params)
        if self.action == "accept":
            return types.ElicitResult(
                action="accept", content={"confirm": self.confirm}
            )
        return types.ElicitResult(action=self.action)


def _client(server, *, opt_in: bool, asker=None, form: bool = True) -> Client:
    kwargs = {}
    if asker is not None:
        kwargs["elicitation_callback"] = asker
        kwargs["elicitation_capabilities"] = (
            types.ElicitationCapability()
            if form
            else types.ElicitationCapability(url=types.UrlElicitationCapability())
        )
    return Client(server, extensions=[OPT_IN] if opt_in else None, **kwargs)


def _write(nc, path):
    return getattr(getattr(nc, path[0]), path[1])


def _text(result) -> str:
    return result.content[0].text


async def _listing(client) -> dict:
    return {t.name: t for t in (await client.list_tools()).tools}


# --- tools/list -------------------------------------------------------------


async def test_opted_in_listing_marks_exactly_the_confirmed_tools(nc):
    """AC-1: C1 on each C3 tool and on no other built-in tool."""
    async with _client(_server(), opt_in=True, asker=Asker()) as client:
        tools = await _listing(client)
    marked = {
        name
        for name, t in tools.items()
        if (t.meta or {}).get(cw.CONFIRMATION_META_KEY) == "elicitation"
    }
    assert marked == cw.CONFIRMED_TOOLS
    for name in cw.CONFIRMED_TOOLS:
        meta = tools[name].meta or {}
        assert "nextcloud-mcp/effect" not in meta
        assert not (tools[name].annotations and tools[name].annotations.read_only_hint)


async def test_input_schemas_are_unchanged_by_the_confirmation(nc):
    """AC-2: the Resolve-d parameter never reaches inputSchema."""
    async with _client(_server(), opt_in=True, asker=Asker()) as client:
        tools = await _listing(client)
    for name, args in EXPECTED_ARGS.items():
        assert set(tools[name].input_schema["properties"]) == args, name


async def test_listing_without_opt_in_has_no_marker_even_with_elicitation(nc):
    """AC-20 (listing half)."""
    async with _client(_server(), opt_in=False, asker=Asker()) as client:
        tools = await _listing(client)
    assert all(cw.CONFIRMATION_META_KEY not in (t.meta or {}) for t in tools.values())


async def test_an_opted_in_listing_does_not_leak_into_the_next(nc):
    """AC-22: the registered tools are never changed."""
    server = _server()
    async with _client(server, opt_in=True, asker=Asker()) as client:
        first = await _listing(client)
    async with _client(server, opt_in=False) as client:
        second = await _listing(client)
    key = cw.CONFIRMATION_META_KEY
    assert (first["nc_notes_create_note"].meta or {}).get(key) == "elicitation"
    assert key not in (second["nc_notes_create_note"].meta or {})
    registered = server._tool_manager.get_tool("nc_notes_create_note")
    assert key not in (registered.meta or {})


def test_a_listing_without_request_context_has_no_marker(nc):
    """AC-22: no request context is the closed side."""
    server = _server()
    tools = server._tool_manager.list_tools()
    assert all(cw.CONFIRMATION_META_KEY not in (t.meta or {}) for t in tools)


# --- tools/call -------------------------------------------------------------


@pytest.mark.parametrize("name", ["nc_notes_create_note", "deck_create_card"])
async def test_without_opt_in_or_elicitation_the_write_runs_unasked(nc, name):
    """AC-3."""
    args, path = CALLS[name]
    async with _client(_server(), opt_in=False) as client:
        result = await client.call_tool(name, args)
    assert result.is_error is False, result.content
    _write(nc, path).assert_awaited_once()


async def test_elicitation_without_opt_in_writes_unasked(nc):
    """AC-20 (call half)."""
    asker = Asker(action="decline")
    args, path = CALLS["nc_notes_create_note"]
    async with _client(_server(), opt_in=False, asker=asker) as client:
        result = await client.call_tool("nc_notes_create_note", args)
    assert result.is_error is False, result.content
    assert asker.asked == []
    _write(nc, path).assert_awaited_once()
    assert result.structured_content["id"] == 8


@pytest.mark.parametrize("name", sorted(cw.CONFIRMED_TOOLS))
async def test_opted_in_accept_asks_once_then_writes(nc, name):
    """AC-4 (accept), C2 schema."""
    asker = Asker()
    args, path = CALLS[name]
    async with _client(_server(), opt_in=True, asker=asker) as client:
        result = await client.call_tool(name, args)
    assert result.is_error is False, result.content
    assert len(asker.asked) == 1
    schema = asker.asked[0].requested_schema
    assert set(schema["properties"]) == {"confirm"}
    assert schema["properties"]["confirm"]["type"] == "boolean"
    assert schema["required"] == ["confirm"]
    _write(nc, path).assert_awaited_once()


@pytest.mark.parametrize("name", sorted(cw.CONFIRMED_TOOLS))
@pytest.mark.parametrize(
    "asker",
    [
        lambda: Asker(action="decline"),
        lambda: Asker(action="cancel"),
        lambda: Asker(confirm=False),
    ],
    ids=["decline", "cancel", "confirm-false"],
)
async def test_opted_in_refusals_write_nothing(nc, name, asker):
    """AC-4 (decline, cancel, confirm: false)."""
    asker = asker()
    args, path = CALLS[name]
    async with _client(_server(), opt_in=True, asker=asker) as client:
        result = await client.call_tool(name, args)
    assert result.is_error is True
    assert _text(result).startswith("Not changed:")
    assert len(asker.asked) == 1
    _write(nc, path).assert_not_awaited()


@pytest.mark.parametrize("name", ["nc_notes_create_note", "deck_create_card"])
@pytest.mark.parametrize("mode", ["none", "url"])
async def test_opted_in_without_form_elicitation_is_refused(nc, name, mode):
    """AC-21."""
    asker = Asker() if mode == "url" else None
    args, path = CALLS[name]
    async with _client(_server(), opt_in=True, asker=asker, form=False) as client:
        result = await client.call_tool(name, args)
    assert result.is_error is True
    assert _text(result).startswith("Not changed:")
    assert asker is None or asker.asked == []
    _write(nc, path).assert_not_awaited()


# --- the question -----------------------------------------------------------


async def _question(name, args) -> str:
    ctx = MagicMock()
    ctx.client_capabilities = types.ClientCapabilities(
        elicitation=types.ElicitationCapability(),
        extensions={cw.CONFIRM_WRITES_EXTENSION: {}},
    )
    resolver = notes_mod if name.startswith("nc_notes") else deck_mod
    fn = getattr(resolver, name)
    marker = fn.__annotations__["confirmation"].__metadata__[0]
    out = await marker.fn(ctx=ctx, **_resolver_args(marker.fn, args))
    assert isinstance(out, cw.Elicit)
    return out.message, out.schema.model_json_schema()


def _resolver_args(fn, args):
    import inspect

    params = inspect.signature(fn).parameters
    return {k: args.get(k, params[k].default) for k in params if k != "ctx"}


EXPECTED_IN_QUESTION = {
    "nc_notes_create_note": ["Create Note", "Shopping", "Home", "Milk and bread"],
    "nc_notes_update_note": ["Update Note", "Shopping", "Home", "Shopping list"],
    "nc_notes_append_content": ["Append to Note", "Shopping", "Eggs"],
    "deck_create_card": ["Create Card", "Party", "To do", "Book venue", "Hall"],
    "deck_update_card": ["Update Card", "Party", "To do", "Book the venue"],
    "deck_create_card_comment": ["Comment on Card", "Book venue", "Deposit paid"],
}


@pytest.mark.parametrize("name", sorted(cw.CONFIRMED_TOOLS))
async def test_question_names_target_and_content_and_is_deterministic(nc, name):
    """AC-5."""
    args, _ = CALLS[name]
    first = await _question(name, args)
    second = await _question(name, args)
    assert first == second
    for part in EXPECTED_IN_QUESTION[name]:
        assert part in first[0], (name, part, first[0])


async def test_update_question_shows_only_changed_fields(nc):
    args = dict(CALLS["nc_notes_update_note"][0], category="Home")
    message, _ = await _question("nc_notes_update_note", args)
    changes = message.split("Changes:\n", 1)[1]
    assert changes == "Title: Shopping list"


async def test_long_content_is_cut_with_a_left_out_line(nc):
    """AC-5, C0.1."""
    content = "x" * (cw.CONTENT_LIMIT + 25)
    args = {"title": "Long", "content": content, "category": ""}
    message, _ = await _question("nc_notes_create_note", args)
    assert "x" * cw.CONTENT_LIMIT in message
    assert "x" * (cw.CONTENT_LIMIT + 1) not in message
    assert message.endswith("[25 more characters left out]")


@pytest.mark.parametrize(
    "failure",
    [AsyncMock(side_effect=RuntimeError("lookup failed")), None],
    ids=["raises", "unknown-id"],
)
async def test_unreadable_target_is_not_asked_and_not_written(nc, failure):
    """AC-6."""
    if failure is None:
        from httpx2 import HTTPStatusError, Request, Response

        request = Request("GET", "https://nextcloud.example.com/")
        failure = AsyncMock(
            side_effect=HTTPStatusError(
                "404", request=request, response=Response(404, request=request)
            )
        )
    nc.notes.get_note = failure
    asker = Asker()
    args, path = CALLS["nc_notes_update_note"]
    async with _client(_server(), opt_in=True, asker=asker) as client:
        result = await client.call_tool("nc_notes_update_note", dict(args, note_id=999))
    assert result.is_error is True
    assert _text(result).startswith("Not changed:")
    assert asker.asked == []
    _write(nc, path).assert_not_awaited()


async def test_caller_without_scope_gets_scope_error_and_no_question(nc, mocker):
    """AC-7."""
    token = AccessToken(token="t", client_id="c", scopes=["notes.read"])
    mocker.patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_access_token",
        return_value=token,
    )
    reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        asker = Asker()
        args, path = CALLS["nc_notes_create_note"]
        async with _client(_server(), opt_in=True, asker=asker) as client:
            result = await client.call_tool("nc_notes_create_note", args)
    finally:
        auth_context_var.reset(reset)
    assert result.is_error is True
    assert "notes.write" in _text(result)
    assert asker.asked == []
    _write(nc, path).assert_not_awaited()
