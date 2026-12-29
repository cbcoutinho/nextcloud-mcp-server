"""Server-layer tests for the Mail write tools (GH #1148 and friends).

These register the Mail tools on a fresh ``MCPServer`` and invoke each tool's
underlying function directly, mirroring ``test_webdav_tools_exclusion.py``.
The point is the wiring the client-layer tests can't see: which flags a tool
forwards, that a tag name is resolved to the server's own ``imapLabel`` before
being used in a URL, and that the tools return typed ``BaseResponse`` models.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from nextcloud_client.mail import AttachmentsDroppedError, InvalidSearchFilter
from pydantic import ValidationError

from nextcloud_mcp_server.models.auth import CORE_SCOPES
from nextcloud_mcp_server.models.mail import (
    MailActionResponse,
    MailTagResponse,
    SaveDraftResponse,
)
from nextcloud_mcp_server.server import AVAILABLE_APPS
from nextcloud_mcp_server.server import mail as mail_module
from nextcloud_mcp_server.server.mail import configure_mail_tools
from nextcloud_mcp_server.server.semantic import configure_semantic_tools
from nextcloud_mcp_server.server.tag_exclusion import FileAccessPolicy

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def basicauth_mode():
    """Pin ``require_scopes`` to the BasicAuth pass-through path.

    Same rationale as the WebDAV tool tests: these call tool functions with no
    transport and so no verified token, and the decorator correctly denies that
    under any OAuth-style mode.
    """
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture
def mail_tools() -> dict:
    """Register the Mail tools on a fresh MCPServer and return them by name."""
    mcp = MCPServer(name="test-mail-tools")
    configure_mail_tools(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}


@pytest.fixture
def fake_mail(mocker):
    """Install a mock mail client and hand back its ``mail`` namespace."""
    mail = AsyncMock()
    mail.list_accounts.return_value = []
    client = SimpleNamespace(mail=mail, webdav=AsyncMock())

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.mail.get_client", side_effect=fake_get_client
    )
    return mail


def _ctx() -> SimpleNamespace:
    ctx = SimpleNamespace()
    ctx.request_context = SimpleNamespace()
    return ctx


async def test_set_flags_forwards_only_the_flags_given(mail_tools, fake_mail):
    """Omitted flags must not be sent — sending them would clobber their state."""
    result = await mail_tools["nc_mail_set_flags"].fn(42, _ctx(), seen=True)

    assert isinstance(result, MailActionResponse)
    assert result.message_id == 42
    fake_mail.set_flags.assert_awaited_once_with(42, {"seen": True})


async def test_set_flags_marks_unread(mail_tools, fake_mail):
    """GH #1148's other direction: seen=False puts a message back to unread."""
    await mail_tools["nc_mail_set_flags"].fn(42, _ctx(), seen=False)

    fake_mail.set_flags.assert_awaited_once_with(42, {"seen": False})


async def test_set_flags_maps_junk_to_the_imap_keyword(mail_tools, fake_mail):
    """``junk`` is a custom IMAP keyword, spelled ``$junk`` on the wire."""
    await mail_tools["nc_mail_set_flags"].fn(
        42, _ctx(), flagged=True, answered=False, junk=True
    )

    fake_mail.set_flags.assert_awaited_once_with(
        42, {"flagged": True, "answered": False, "$junk": True}
    )


async def test_set_flags_without_any_flag_is_an_error(mail_tools, fake_mail):
    """A no-flag call would be a silent no-op reported as success."""
    # Setup hoisted out of the with-block so only the call under test can raise
    # (python:S5778).
    set_flags = mail_tools["nc_mail_set_flags"].fn
    ctx = _ctx()
    with pytest.raises(MCPError):
        await set_flags(42, ctx)

    fake_mail.set_flags.assert_not_awaited()


async def test_set_tag_resolves_the_label_server_side(mail_tools, fake_mail):
    """The tag route addresses tags by ``imapLabel``, which the server derives.

    Re-deriving it client-side would mean reimplementing the Mail app's
    modified-UTF-7 encoding; instead the create-or-get response supplies it.
    """
    fake_mail.ensure_tag.return_value = {
        "id": 7,
        "displayName": "AI Index",
        "imapLabel": "$ai_index",
    }

    result = await mail_tools["nc_mail_set_tag"].fn(42, "AI Index", _ctx())

    assert isinstance(result, MailTagResponse)
    assert result.tag.id == 7
    assert result.tag.imap_label == "$ai_index"
    assert result.message_id == 42
    fake_mail.ensure_tag.assert_awaited_once_with("AI Index")
    fake_mail.set_tag.assert_awaited_once_with(42, "$ai_index")


async def test_remove_tag_resolves_the_same_way(mail_tools, fake_mail):
    fake_mail.ensure_tag.return_value = {"id": 7, "imapLabel": "$ai_index"}

    await mail_tools["nc_mail_remove_tag"].fn(42, "AI Index", _ctx())

    fake_mail.remove_tag.assert_awaited_once_with(42, "$ai_index")


async def test_create_tag_returns_the_id_used_by_the_tags_filter(mail_tools, fake_mail):
    """The tag id is the only way to build a ``tags:<id>`` listing filter."""
    fake_mail.ensure_tag.return_value = {
        "id": 7,
        "displayName": "AI Index",
        "imapLabel": "$ai_index",
        "color": "#0082c9",
    }

    result = await mail_tools["nc_mail_create_tag"].fn("AI Index", _ctx())

    assert result.tag.id == 7
    assert result.message_id is None


async def test_move_returns_typed_response(mail_tools, fake_mail):
    moved = await mail_tools["nc_mail_move_message"].fn(42, 9, _ctx())

    assert isinstance(moved, MailActionResponse)
    fake_mail.move_message.assert_awaited_once_with(42, 9)


_TRASH_ID = 5


def _locate(fake_mail, mailbox_id: int | None, *, trash_id: int | None = _TRASH_ID):
    fake_mail.get_message_location.return_value = {
        "account_id": 3,
        "mailbox_id": mailbox_id,
    }
    fake_mail.list_accounts.return_value = [
        {"id": 3, "emailAddress": "a@example.org", "trashMailboxId": trash_id}
    ]


async def test_delete_in_trash_without_permanent_is_refused(mail_tools, fake_mail):
    _locate(fake_mail, _TRASH_ID)

    with pytest.raises(MCPError) as exc:
        await mail_tools["nc_mail_delete_message"].fn(42, _ctx())

    message = str(exc.value)
    assert "already in Trash" in message
    assert "nothing was changed" in message
    assert "permanent=true" in message
    fake_mail.delete_message.assert_not_awaited()
    fake_mail.move_message.assert_not_awaited()


async def test_delete_in_trash_with_permanent_expunges(mail_tools, fake_mail):
    _locate(fake_mail, _TRASH_ID)

    result = await mail_tools["nc_mail_delete_message"].fn(42, _ctx(), permanent=True)

    assert isinstance(result, MailActionResponse)
    assert "permanently" in result.message
    fake_mail.delete_message.assert_awaited_once_with(42)
    fake_mail.move_message.assert_not_awaited()


@pytest.mark.parametrize("permanent", [False, True])
async def test_delete_outside_trash_moves_to_trash(mail_tools, fake_mail, permanent):
    _locate(fake_mail, 1)

    result = await mail_tools["nc_mail_delete_message"].fn(
        42, _ctx(), permanent=permanent
    )

    assert isinstance(result, MailActionResponse)
    assert "Trash" in result.message
    fake_mail.move_message.assert_awaited_once_with(42, _TRASH_ID)
    fake_mail.delete_message.assert_not_awaited()


def _status_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "http://nc/apps/mail/api/messages/42/body")
    return httpx2.HTTPStatusError(
        "boom", request=request, response=httpx2.Response(status, request=request)
    )


async def _assert_delete_refused(mail_tools, fake_mail, *needles: str) -> None:
    with pytest.raises(MCPError) as exc:
        await mail_tools["nc_mail_delete_message"].fn(42, _ctx(), permanent=True)
    for needle in needles:
        assert needle in str(exc.value)
    fake_mail.delete_message.assert_not_awaited()
    fake_mail.move_message.assert_not_awaited()


async def test_delete_refused_when_lookup_fails(mail_tools, fake_mail):
    fake_mail.get_message_location.side_effect = _status_error(500)
    await _assert_delete_refused(
        mail_tools, fake_mail, "nothing was changed", "look up its mailbox"
    )


async def test_delete_refused_when_lookup_has_network_error(mail_tools, fake_mail):
    fake_mail.get_message_location.side_effect = httpx2.ConnectError("down")
    await _assert_delete_refused(mail_tools, fake_mail, "nothing was changed")


@pytest.mark.parametrize("status", [403, 404])
async def test_delete_unknown_id_keeps_not_found_mapping(mail_tools, fake_mail, status):
    fake_mail.get_message_location.side_effect = _status_error(status)
    await _assert_delete_refused(
        mail_tools, fake_mail, f"Failed deleting message 42: HTTP {status}"
    )


async def test_delete_refused_without_mailbox_id(mail_tools, fake_mail):
    _locate(fake_mail, None)
    await _assert_delete_refused(
        mail_tools, fake_mail, "nothing was changed", "mailbox"
    )


async def test_delete_refused_when_account_not_listed(mail_tools, fake_mail):
    _locate(fake_mail, 1)
    fake_mail.list_accounts.return_value = [{"id": 99, "trashMailboxId": _TRASH_ID}]
    await _assert_delete_refused(
        mail_tools, fake_mail, "nothing was changed", "account 3"
    )


async def test_delete_refused_when_trash_mailbox_is_null(mail_tools, fake_mail):
    _locate(fake_mail, 1, trash_id=None)
    await _assert_delete_refused(
        mail_tools, fake_mail, "nothing was changed", "no trash mailbox"
    )


async def test_get_message_source_returns_raw_text(mail_tools, fake_mail):
    fake_mail.get_message_raw.return_value = "From: a@b.com\r\nSubject: hi\r\n\r\nbody"

    result = await mail_tools["nc_mail_get_message_source"].fn(42, _ctx())

    assert result.message_id == 42
    assert result.source.startswith("From: a@b.com")


def test_write_tools_are_registered_with_the_write_scope(mail_tools):
    """A write tool that slipped through with mail.read would be over-granted."""
    write_tools = [
        "nc_mail_set_flags",
        "nc_mail_create_tag",
        "nc_mail_set_tag",
        "nc_mail_remove_tag",
        "nc_mail_move_message",
        "nc_mail_delete_message",
    ]
    for name in write_tools:
        assert list(mail_tools[name].fn._required_scopes) == ["mail.write"], name


def test_every_tool_scope_is_grantable():
    """Every scope a tool requires must be in CORE_SCOPES.

    A scope missing from that set cannot be granted through the provisioning
    path, so the tool is unreachable in OAuth mode while still working under
    BasicAuth (where ``require_scopes`` short-circuits) — which is how
    ``mail.send`` stayed broken unnoticed. This walks every registered app so
    the next omission fails here rather than in a deployment.

    ``configure_semantic_tools`` is registered explicitly because
    ``AVAILABLE_APPS`` deliberately excludes it (semantic search is a
    cross-app feature gated by VECTOR_SYNC_ENABLED, see server/__init__.py).
    That exclusion was the hole this test had: ``semantic.read`` shipped
    ungrantable and undetected (GH #1277).
    """
    mcp = MCPServer(name="test-all-tools")
    for configure in (*AVAILABLE_APPS.values(), configure_semantic_tools):
        configure(mcp)

    required = {
        scope
        for tool in mcp._tool_manager.list_tools()
        for scope in getattr(tool.fn, "_required_scopes", ())
    }
    assert required <= CORE_SCOPES, (
        f"scopes used by tools but not grantable: {sorted(required - CORE_SCOPES)}"
    )


# --- Drafts -----------------------------------------------------------------


def _saved_draft(draft_id: int = 42) -> dict:
    """What ``MailClient.save_draft`` returns after a successful create + move."""
    return {
        "draft": {"id": draft_id, "accountId": 1, "subject": "Re: Hi"},
        "response": {"status": "success", "data": "Message moved to IMAP"},
    }


def _validated(tool, **arguments) -> dict:
    """Run the SDK's own argument validation, as ``call_tool`` does.

    Recipient handling lives in that validation (JSON-string decoding, the
    ``MailRecipient`` model), so tests that call ``tool.fn`` directly would not
    show what a real client gets.
    """
    return tool.fn_metadata.validate_arguments(arguments)


async def _call(tool, **arguments):
    """Validate like ``call_tool``, then run the tool function."""
    return await tool.fn(ctx=_ctx(), **_validated(tool, **arguments))


async def test_save_draft_parses_recipients_and_returns_a_typed_response(
    mail_tools, fake_mail
):
    """JSON recipients reach the client as dicts, and nothing reaches send."""
    fake_mail.save_draft.return_value = _saved_draft()

    result = await _call(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to='[{"label": "Alice", "email": "alice@example.com"}]',
        subject="Re: Hi",
        body="Thanks!",
        cc='[{"email": "bob@example.com"}]',
    )

    assert isinstance(result, SaveDraftResponse)
    assert result.success is True
    assert result.account_id == 1
    assert result.subject == "Re: Hi"
    assert result.move_result == "Message moved to IMAP"
    assert "Nothing was sent" in result.message
    # The staging id is stale once the draft is on IMAP, so it is not returned.
    assert "draft_id" not in result.model_dump()
    fake_mail.save_draft.assert_awaited_once_with(
        account_id=1,
        to=[{"email": "alice@example.com", "label": "Alice"}],
        subject="Re: Hi",
        body="Thanks!",
        is_html=False,
        cc=[{"email": "bob@example.com"}],
        bcc=None,
        attachment_paths=None,
    )
    fake_mail.send_message.assert_not_awaited()


def test_save_draft_has_no_ai_marker_parameter(mail_tools):
    """Every draft is marked as AI-generated, so the agent gets no knob for it."""
    params = mail_tools["nc_mail_save_draft"].parameters["properties"]
    assert not any("ai" in name.split("_") for name in params)


async def test_save_draft_accepts_a_draft_without_recipients(mail_tools, fake_mail):
    """Unlike sending, a draft may be saved before its recipients are known."""
    fake_mail.save_draft.return_value = _saved_draft()

    await _call(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="Hi",
        body="body",
    )

    assert fake_mail.save_draft.await_args.kwargs["to"] == []


async def test_save_draft_failure_says_nothing_was_sent(mail_tools, fake_mail):
    """An agent must not read a failed save as "maybe it went out"."""
    request = httpx2.Request(
        "POST", "http://test.local/index.php/apps/mail/api/drafts/move/42"
    )
    response = httpx2.Response(
        500,
        request=request,
        text='{"status":"error","message":"Could not save draft message"}',
    )
    fake_mail.save_draft.side_effect = httpx2.HTTPStatusError(
        "HTTP 500", request=request, response=response
    )
    kwargs = _validated(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="Hi",
        body="body",
    )
    save_draft = mail_tools["nc_mail_save_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError) as exc_info:
        await save_draft(ctx=ctx, **kwargs)

    message = str(exc_info.value)
    assert "500" in message
    assert "Could not save draft message" in message
    assert "Nothing was sent" in message


def test_save_draft_requires_only_the_draft_scope(mail_tools):
    """mail.draft stands alone: neither mail.send nor mail.write may be required.

    Requiring either would make the tool unusable on exactly the deployments it
    is for, the ones that withhold mail.send.
    """
    assert list(mail_tools["nc_mail_save_draft"].fn._required_scopes) == ["mail.draft"]


DRAFT_TOOLS = ("nc_mail_save_draft", "nc_mail_update_draft")


def test_update_draft_requires_only_the_draft_scope(mail_tools):
    """Revising a draft stands on mail.draft alone, like saving one."""
    assert list(mail_tools["nc_mail_update_draft"].fn._required_scopes) == [
        "mail.draft"
    ]


def test_no_other_mail_tool_accepts_the_draft_scope(mail_tools):
    """mail.draft must not open up sending, moving or deleting mail.

    nc_mail_update_draft deletes a message, but only the draft it verified
    to be in the Drafts mailbox (see the update tests below).
    """
    for name, tool in mail_tools.items():
        if name not in DRAFT_TOOLS:
            assert "mail.draft" not in tool.fn._required_scopes, name


def test_save_draft_annotations_and_description(mail_tools):
    """ADR-017 create semantics; destructive_hint must be explicitly false,
    since MCP defaults it to true for a tool that is not read-only."""
    tool = mail_tools["nc_mail_save_draft"]

    assert tool.title == "Save Mail Draft"
    assert tool.annotations.read_only_hint is not True
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.idempotent_hint is False
    assert tool.annotations.open_world_hint is True
    assert "WITHOUT sending" in tool.description


# --- Recipients ---------------------------------------------------------------
#
# ``to``, ``cc`` and ``bcc`` used to be typed ``str``. For any annotation other
# than ``str`` the SDK JSON-decodes string arguments before validation, so a
# ``cc`` passed as a JSON string became a list and failed ``str | None``: cc and
# bcc could not be passed at all. Encoding the list twice got past validation,
# and the Mail app answered the decoded string with a bare 500.

RECIPIENT_FIELDS = ("to", "cc", "bcc")
WRITE_TOOLS = ("nc_mail_send_message", "nc_mail_save_draft")


@pytest.mark.parametrize("tool_name", WRITE_TOOLS)
@pytest.mark.parametrize("field", RECIPIENT_FIELDS)
def test_recipient_schema_advertises_an_array(mail_tools, tool_name, field):
    """Clients read the schema to decide what to send, so it must offer an array."""
    prop = mail_tools[tool_name].parameters["properties"][field]
    variants = prop.get("anyOf", [prop])

    assert [v["type"] for v in variants if v.get("type") != "null"] == ["array"]


@pytest.mark.parametrize("tool_name", WRITE_TOOLS)
@pytest.mark.parametrize(
    "cc",
    [
        [{"label": "Nassrin", "email": "nassrin@example.com"}],
        '[{"label": "Nassrin", "email": "nassrin@example.com"}]',
    ],
    ids=["array", "json-string"],
)
async def test_cc_reaches_the_mail_client(mail_tools, fake_mail, tool_name, cc):
    """The call that failed in practice: a reply with one CC, in either form."""
    fake_mail.save_draft.return_value = _saved_draft()

    await _call(
        mail_tools[tool_name],
        account_id=5,
        to=[{"label": "Joyce", "email": "joyce@example.com"}],
        cc=cc,
        subject="Re: Hi",
        body="Done.",
    )

    client_call = getattr(fake_mail, tool_name.removeprefix("nc_mail_"))
    kwargs = client_call.await_args.kwargs
    assert kwargs["to"] == [{"email": "joyce@example.com", "label": "Joyce"}]
    assert kwargs["cc"] == [{"email": "nassrin@example.com", "label": "Nassrin"}]
    assert kwargs["bcc"] is None


async def test_send_message_forwards_references(mail_tools, fake_mail):
    await _call(
        mail_tools["nc_mail_send_message"],
        account_id=5,
        to=[{"email": "joyce@example.com"}],
        subject="Re: Hi",
        body="Done.",
        references="<abc@example.com>",
    )

    fake_mail.send_message.assert_awaited_once_with(
        account_id=5,
        to=[{"email": "joyce@example.com"}],
        subject="Re: Hi",
        body="Done.",
        is_html=False,
        cc=None,
        bcc=None,
        references="<abc@example.com>",
        attachment_paths=None,
    )


async def test_send_message_allows_bcc_only(mail_tools, fake_mail):
    """An announcement that hides its recipients has an empty ``to``."""
    await _call(
        mail_tools["nc_mail_send_message"],
        account_id=5,
        to=[],
        bcc=[{"email": "list@example.com"}],
        subject="News",
        body="body",
    )

    kwargs = fake_mail.send_message.await_args.kwargs
    assert kwargs["to"] == []
    assert kwargs["bcc"] == [{"email": "list@example.com"}]


async def test_send_message_without_any_recipient_sends_nothing(mail_tools, fake_mail):
    kwargs = _validated(
        mail_tools["nc_mail_send_message"],
        account_id=5,
        to=[],
        subject="Hi",
        body="body",
    )
    send = mail_tools["nc_mail_send_message"].fn
    ctx = _ctx()

    with pytest.raises(MCPError, match="No recipients.*Nothing was sent"):
        await send(ctx=ctx, **kwargs)
    fake_mail.send_message.assert_not_awaited()


async def test_recipient_address_is_stripped(mail_tools, fake_mail):
    await _call(
        mail_tools["nc_mail_send_message"],
        account_id=5,
        to=[{"email": "  joyce@example.com "}],
        subject="Hi",
        body="body",
    )

    assert fake_mail.send_message.await_args.kwargs["to"] == [
        {"email": "joyce@example.com"}
    ]


@pytest.mark.parametrize("tool_name", WRITE_TOOLS)
@pytest.mark.parametrize(
    "to",
    [
        pytest.param("not json", id="not-json"),
        pytest.param('{"email": "a@b.com"}', id="object-not-array"),
        pytest.param('[{"label": "no address"}]', id="no-email"),
        pytest.param('["a@b.com"]', id="bare-string-entry"),
        pytest.param([{"email": "joyce"}], id="no-at-sign"),
        pytest.param([{"email": "jo yce@example.com"}], id="inner-space"),
        pytest.param(
            json.dumps(json.dumps([{"email": "a@b.com"}])), id="double-encoded"
        ),
    ],
)
def test_malformed_recipients_fail_validation_naming_the_field(
    mail_tools, tool_name, to
):
    """What a client gets for a bad list: a validation error that names ``to``,
    raised before the tool runs, so nothing reaches the Mail app."""
    with pytest.raises(ValidationError) as exc_info:
        _validated(
            mail_tools[tool_name], account_id=5, to=to, subject="Hi", body="body"
        )

    assert {error["loc"][0] for error in exc_info.value.errors()} == {"to"}


async def test_list_messages_reports_an_invalid_filter(mail_tools, fake_mail):
    """GH #1876: a bad start:/end: value names the filter, not a Mail failure."""
    fake_mail.list_messages.side_effect = InvalidSearchFilter("start: expects ...")
    list_messages = mail_tools["nc_mail_list_messages"].fn
    ctx = _ctx()
    with pytest.raises(MCPError, match="Invalid search_filter: start: expects"):
        await list_messages(1, ctx, search_filter="start:yesterday")


async def test_list_messages_does_not_blame_the_filter_for_other_value_errors(
    mail_tools, fake_mail
):
    """A JSON decode error is a ValueError too, and must not read as a bad filter."""
    fake_mail.list_messages.side_effect = json.JSONDecodeError("bad", "", 0)
    list_messages = mail_tools["nc_mail_list_messages"].fn
    ctx = _ctx()
    with pytest.raises(json.JSONDecodeError):
        await list_messages(1, ctx, search_filter="start:2026-11-01")


# --- GH #1933: editor mode and signature -----------------------------------


def _account(editor_mode: str = "plaintext", signature: str | None = None) -> dict:
    return {
        "id": 1,
        "emailAddress": "me@example.com",
        "editorMode": editor_mode,
        "signature": signature,
    }


@pytest.mark.parametrize(
    ("editor_mode", "signature", "is_html", "expected_body", "expected_html"),
    [
        ("plaintext", None, None, "Hi", False),
        ("richtext", None, None, "<p>Hi</p>", True),
        # An explicit is_html wins over the editor mode.
        ("richtext", None, False, "Hi", False),
        ("plaintext", "Me\nACME", None, "Hi\n\n-- \nMe\nACME", False),
        (
            "plaintext",
            "<p>Me <b>A&amp;B</b></p><p>ACME</p>",
            None,
            "Hi\n\n-- \nMe A&B\nACME",
            False,
        ),
        # Link targets survive the HTML-to-text conversion.
        (
            "plaintext",
            '<p><a href="https://acme.example">ACME</a></p>',
            None,
            "Hi\n\n-- \nACME (https://acme.example)",
            False,
        ),
        # A link whose text is its address is not repeated.
        (
            "plaintext",
            '<a href="https://acme.example">https://acme.example</a>',
            None,
            "Hi\n\n-- \nhttps://acme.example",
            False,
        ),
        # A signature that carries its own separator does not get a second one.
        ("plaintext", "-- \nMe", None, "Hi\n\n-- \nMe", False),
        ("plaintext", "--\nMe", None, "Hi\n\n--\nMe", False),
        # A plain signature with ">" is not mistaken for HTML.
        (
            "richtext",
            "-> Me",
            None,
            '<p>Hi</p><br><div class="signature">-&gt; Me</div>',
            True,
        ),
        (
            "richtext",
            "<p>Me</p>",
            None,
            '<p>Hi</p><br><div class="signature"><p>Me</p></div>',
            True,
        ),
        (
            "richtext",
            "Me & co\nACME",
            None,
            '<p>Hi</p><br><div class="signature">Me &amp; co<br>ACME</div>',
            True,
        ),
    ],
)
async def test_save_draft_follows_editor_mode_and_appends_signature(
    mail_tools, fake_mail, editor_mode, signature, is_html, expected_body, expected_html
):
    fake_mail.list_accounts.return_value = [_account(editor_mode, signature)]
    fake_mail.save_draft.return_value = _saved_draft()
    body = "<p>Hi</p>" if expected_html else "Hi"
    extra = {} if is_html is None else {"is_html": is_html}

    await _call(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="s",
        body=body,
        **extra,
    )

    kwargs = fake_mail.save_draft.await_args.kwargs
    assert kwargs["body"] == expected_body
    assert kwargs["is_html"] is expected_html


async def test_send_message_signature_opt_out_skips_account_lookup(
    mail_tools, fake_mail
):
    fake_mail.list_accounts.return_value = [_account("richtext", "Me")]

    await _call(
        mail_tools["nc_mail_send_message"],
        account_id=1,
        to=[{"email": "a@example.com"}],
        subject="s",
        body="Hi",
        is_html=False,
        include_signature=False,
    )

    fake_mail.list_accounts.assert_not_awaited()
    kwargs = fake_mail.send_message.await_args.kwargs
    assert kwargs["body"] == "Hi"
    assert kwargs["is_html"] is False


async def test_plain_body_is_converted_when_editor_mode_picks_html(
    mail_tools, fake_mail
):
    """An agent that omits is_html on a richtext account keeps its line breaks."""
    fake_mail.list_accounts.return_value = [_account("richtext")]
    fake_mail.save_draft.return_value = _saved_draft()

    await _call(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="s",
        body="Hi & bye\r\n\nMe",
    )

    kwargs = fake_mail.save_draft.await_args.kwargs
    # CRLF and LF both become a single <br>, with no stray carriage return.
    assert kwargs["body"] == "Hi &amp; bye<br><br>Me"
    assert kwargs["is_html"] is True


async def test_plain_body_with_angle_brackets_is_still_converted(mail_tools, fake_mail):
    """``>`` in prose or a quoted line does not make a body HTML."""
    fake_mail.list_accounts.return_value = [_account("richtext")]
    fake_mail.save_draft.return_value = _saved_draft()

    await _call(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="s",
        body="a > b\n> quoted",
    )

    assert fake_mail.save_draft.await_args.kwargs["body"] == "a &gt; b<br>&gt; quoted"


async def test_send_message_appends_signature(mail_tools, fake_mail):
    """The plain-text signature follows the RFC 3676 separator."""
    fake_mail.list_accounts.return_value = [_account("plaintext", "Me")]

    await _call(
        mail_tools["nc_mail_send_message"],
        account_id=1,
        to=[{"email": "a@example.com"}],
        subject="s",
        body="Hi",
    )

    assert fake_mail.send_message.await_args.kwargs["body"] == "Hi\n\n-- \nMe"


async def test_unknown_account_falls_back_with_a_warning(mail_tools, fake_mail, caplog):
    """An account missing from the listing is logged, then sent plain."""
    fake_mail.list_accounts.return_value = [{**_account("richtext", "Me"), "id": 2}]
    fake_mail.save_draft.return_value = _saved_draft()
    caplog.set_level(logging.WARNING, logger="nextcloud_mcp_server.server.mail")

    await _call(
        mail_tools["nc_mail_save_draft"], account_id=1, to=[], subject="s", body="Hi"
    )

    kwargs = fake_mail.save_draft.await_args.kwargs
    assert (kwargs["body"], kwargs["is_html"]) == ("Hi", False)
    assert "not in the account list" in caplog.text


# --- Attachments --------------------------------------------------------------


@pytest.fixture
def fake_files(mocker, fake_mail):
    """Give the fake client a WebDAV side and stub the per-path file check.

    ``resolve_tool_file_info`` is the same guard the file tools use (tag
    policy, existence, not-a-folder); its own behaviour is covered by the
    tag-exclusion tests, so here it only has to answer or refuse.
    """
    from mcp.server.mcpserver.exceptions import ToolError

    known = {
        "/Documents/invoice.pdf": {"id": 7, "name": "invoice.pdf"},
        "/Photos/a.png": {"id": 8, "name": "a.png"},
    }

    async def resolve(webdav, path, folder_message, *, policy=None):
        assert policy is shared_policy, "each path must reuse the call's policy"
        if path == "/Documents":
            raise ToolError(folder_message)
        if path not in known:
            raise ToolError(f"File not found: {path!r}")
        return {**known[path], "path": path, "is_directory": False}

    shared_policy = object()
    resolver = mocker.patch(
        "nextcloud_mcp_server.server.mail.resolve_tool_file_info",
        side_effect=resolve,
    )
    resolver.policy_builder = mocker.patch(
        "nextcloud_mcp_server.server.mail.get_file_access_policy",
        return_value=shared_policy,
    )
    fake_mail.save_draft.return_value = _saved_draft()
    return resolver


@pytest.mark.parametrize("tool_name", WRITE_TOOLS)
async def test_attachments_reach_the_mail_client(
    mail_tools, fake_mail, fake_files, tool_name
):
    """Paths are normalised, de-duplicated, checked, then forwarded in order."""
    result = await _call(
        mail_tools[tool_name],
        account_id=1,
        to=[{"email": "a@example.com"}],
        subject="Invoice",
        body="Attached.",
        attachments=[
            "Documents/invoice.pdf",
            "/Photos/a.png",
            "/Documents/invoice.pdf/",
        ],
    )

    client_call = getattr(fake_mail, tool_name.removeprefix("nc_mail_"))
    assert client_call.await_args.kwargs["attachment_paths"] == [
        "/Documents/invoice.pdf",
        "/Photos/a.png",
    ]
    assert fake_files.await_count == 2
    assert "2 attachment(s): invoice.pdf, a.png" in result.message


@pytest.mark.parametrize("tool_name", WRITE_TOOLS)
@pytest.mark.parametrize(
    ("path", "reason"),
    [("/Documents/missing.pdf", "File not found"), ("/Documents", "is a folder")],
)
async def test_a_bad_attachment_sends_nothing(
    mail_tools, fake_mail, fake_files, tool_name, path, reason
):
    """Mail would drop the file silently and send anyway, so the tool refuses."""
    with pytest.raises(MCPError) as exc:
        await _call(
            mail_tools[tool_name],
            account_id=1,
            to=[{"email": "a@example.com"}],
            subject="Invoice",
            body="Attached.",
            attachments=["/Photos/a.png", path],
        )

    assert reason in str(exc.value)
    assert "Nothing was sent" in str(exc.value)
    fake_mail.send_message.assert_not_awaited()
    fake_mail.save_draft.assert_not_awaited()


async def test_blank_attachment_path_is_refused(mail_tools, fake_mail, fake_files):
    with pytest.raises(MCPError, match="Empty attachment path"):
        await _call(
            mail_tools["nc_mail_send_message"],
            account_id=1,
            to=[{"email": "a@example.com"}],
            subject="s",
            body="b",
            attachments=["  /  "],
        )
    fake_mail.send_message.assert_not_awaited()


async def test_attachments_need_the_files_read_scope(
    mail_tools, fake_mail, fake_files, mocker
):
    """Attaching reads the file, so mail.send alone must not be enough."""
    mocker.patch(
        "nextcloud_mcp_server.server.mail.check_scopes",
        return_value=(False, {"files.read"}),
    )
    with pytest.raises(MCPError, match="files.read"):
        await _call(
            mail_tools["nc_mail_send_message"],
            account_id=1,
            to=[{"email": "a@example.com"}],
            subject="s",
            body="b",
            attachments=["/Documents/invoice.pdf"],
        )
    fake_files.assert_not_awaited()
    fake_mail.send_message.assert_not_awaited()


async def test_no_attachments_touches_no_files(mail_tools, fake_mail, fake_files):
    """A plain send keeps needing only mail.send and makes no file requests."""
    await _call(
        mail_tools["nc_mail_send_message"],
        account_id=1,
        to=[{"email": "a@example.com"}],
        subject="s",
        body="b",
    )
    fake_files.assert_not_awaited()
    assert fake_mail.send_message.await_args.kwargs["attachment_paths"] is None
    assert list(mail_tools["nc_mail_send_message"].fn._required_scopes) == ["mail.send"]


def test_attachment_count_is_capped(mail_tools):
    with pytest.raises(ValidationError):
        _validated(
            mail_tools["nc_mail_send_message"],
            account_id=1,
            to=[{"email": "a@example.com"}],
            subject="s",
            body="b",
            attachments=[f"/f{i}.txt" for i in range(21)],
        )


async def test_a_refused_attachment_reaches_the_client_as_a_tool_result(
    fake_mail, fake_files
):
    """Over a real client connection, not by calling ``.fn``.

    ``NextcloudMCPServer.call_tool`` turns the tool's MCPError into an
    ``is_error`` result, so a client (and the integration test) sees the
    message in the content rather than a raised protocol error. Pinned here so
    a wrong expectation fails in the unit tier, not only in the GreenMail lane.
    """
    from mcp.client import Client  # noqa: PLC0415

    from nextcloud_mcp_server.errors import NextcloudMCPServer  # noqa: PLC0415

    mcp = NextcloudMCPServer("mail-attachment-errors")
    configure_mail_tools(mcp)
    arguments = {
        "account_id": 1,
        "to": [{"email": "a@example.com"}],
        "subject": "s",
        "body": "b",
        "attachments": ["/Documents/missing.pdf"],
    }

    async with Client(mcp) as client:
        result = await client.call_tool("nc_mail_save_draft", arguments)

    assert result.is_error is True
    text = str(result.content)
    assert "Nothing was sent" in text, text
    assert "/Documents/missing.pdf" in text, text
    fake_mail.save_draft.assert_not_awaited()


async def test_the_tag_policy_is_built_once_per_call(mail_tools, fake_mail, fake_files):
    """Building it costs requests per configured tag, so not once per file."""
    await _call(
        mail_tools["nc_mail_send_message"],
        account_id=1,
        to=[{"email": "a@example.com"}],
        subject="s",
        body="b",
        attachments=["/Documents/invoice.pdf", "/Photos/a.png"],
    )

    assert fake_files.policy_builder.await_count == 1
    assert fake_files.await_count == 2


@pytest.mark.parametrize("tool_name", WRITE_TOOLS)
async def test_attachments_mail_dropped_are_reported_not_sent(
    mail_tools, fake_mail, fake_files, tool_name
):
    """The pre-check passed, but Mail kept fewer files (e.g. view-only share)."""
    client_call = getattr(fake_mail, tool_name.removeprefix("nc_mail_"))
    client_call.side_effect = AttachmentsDroppedError(
        ["/Documents/invoice.pdf", "/Photos/a.png"], ["invoice.pdf"]
    )

    with pytest.raises(MCPError) as exc:
        await _call(
            mail_tools[tool_name],
            account_id=1,
            to=[{"email": "a@example.com"}],
            subject="s",
            body="b",
            attachments=["/Documents/invoice.pdf", "/Photos/a.png"],
        )

    text = str(exc.value)
    assert "kept 1 of 2" in text
    assert "'/Photos/a.png'" in text
    assert "Nothing was sent" in text


# --- Draft attachments and ids ------------------------------------------------


def _saved_with_attachments(*names: str) -> dict:
    """``save_draft``'s result when Mail stored attachments named ``names``."""
    saved = _saved_draft()
    saved["draft"]["attachments"] = [
        {"id": i, "type": "local", "fileName": name} for i, name in enumerate(names)
    ]
    return saved


def _drafts_account(**overrides) -> dict:
    return {
        "id": 1,
        "emailAddress": "me@example.com",
        "editorMode": "plaintext",
        "signature": "Me",
        "draftsMailboxId": 9,
        "trashMailboxId": 4,
        **overrides,
    }


def _listed(database_id: int, subject: str, date: int = 1_700_000_000) -> dict:
    """A Drafts listing entry as ``MessagesController::index`` returns it."""
    return {"databaseId": database_id, "subject": subject, "dateInt": date}


async def test_save_draft_fetches_the_account_once(mail_tools, fake_mail):
    """The body format and signature, and the draft lookup, share one
    account fetch."""
    fake_mail.list_accounts.return_value = [_drafts_account(editorMode="richtext")]
    fake_mail.save_draft.return_value = _saved_draft()
    fake_mail.list_messages.side_effect = [[], [_listed(12, "Offer")]]

    result = await _call(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="Offer",
        body="Hi",
    )

    fake_mail.list_accounts.assert_awaited_once()
    kwargs = fake_mail.save_draft.await_args.kwargs
    assert kwargs["is_html"] is True
    assert "Me" in kwargs["body"]
    assert result.message_id == 12


async def test_save_draft_returns_the_attachment_names(
    mail_tools, fake_mail, fake_files
):
    """The names come from the draft Mail staged, not from the request."""
    fake_mail.save_draft.return_value = _saved_with_attachments("invoice.pdf")

    result = await _call(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="s",
        body="b",
        attachments=["/Documents/invoice.pdf"],
    )

    assert result.attachments == ["invoice.pdf"]


async def test_save_draft_returns_the_id_of_the_one_new_draft(mail_tools, fake_mail):
    """The id that appears in the Drafts listing after the save is the draft's."""
    fake_mail.list_accounts.return_value = [_drafts_account()]
    fake_mail.save_draft.return_value = _saved_draft()
    fake_mail.list_messages.side_effect = [
        [_listed(5, "Offer"), _listed(6, "Other")],
        [_listed(12, "Offer"), _listed(5, "Offer"), _listed(6, "Other")],
    ]

    result = await _call(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="Offer",
        body="b",
        include_signature=False,
        is_html=False,
    )

    assert result.message_id == 12
    # Bounded: a Drafts mailbox in its first sync must not stall the save.
    fake_mail.sync_mailbox.assert_awaited_once_with(9, max_rounds=2)
    # One account fetch serves the body format and the lookup.
    fake_mail.list_accounts.assert_awaited_once()
    assert fake_mail.list_messages.await_args.args == (9,)
    assert "could not be determined" not in result.message


async def test_save_draft_gives_no_id_when_two_new_drafts_match(mail_tools, fake_mail):
    """Two candidates: return no id rather than guess."""
    fake_mail.list_accounts.return_value = [_drafts_account()]
    fake_mail.save_draft.return_value = _saved_draft()
    fake_mail.list_messages.side_effect = [
        [],
        [_listed(12, "Offer"), _listed(13, "Offer")],
    ]

    result = await _call(
        mail_tools["nc_mail_save_draft"], account_id=1, to=[], subject="Offer", body="b"
    )

    assert result.message_id is None
    assert "2 new drafts" in result.message
    assert result.message.endswith("Nothing was sent.")


async def test_save_draft_gives_no_id_for_a_full_oldest_first_listing(
    mail_tools, fake_mail
):
    """Mail sorts by the user's preference; a full oldest-first page may miss it."""
    fake_mail.list_accounts.return_value = [_drafts_account()]
    fake_mail.save_draft.return_value = _saved_draft()
    oldest_first = [_listed(i, "x", date=1_000 + i) for i in range(100)]
    fake_mail.list_messages.side_effect = [
        oldest_first,
        [*oldest_first[1:], _listed(200, "Offer", date=5_000)],
    ]

    result = await _call(
        mail_tools["nc_mail_save_draft"], account_id=1, to=[], subject="Offer", body="b"
    )

    assert result.message_id is None
    assert "oldest first" in result.message


async def test_save_draft_survives_a_failed_lookup(mail_tools, fake_mail, caplog):
    """The draft is saved by then: a lookup failure is a note, not an error."""
    fake_mail.list_accounts.return_value = [_drafts_account()]
    fake_mail.save_draft.return_value = _saved_draft()
    fake_mail.list_messages.return_value = []
    fake_mail.sync_mailbox.side_effect = httpx2.ConnectError("boom")
    caplog.set_level(logging.WARNING, logger="nextcloud_mcp_server.server.mail")

    result = await _call(
        mail_tools["nc_mail_save_draft"], account_id=1, to=[], subject="Offer", body="b"
    )

    assert result.success is True
    assert result.message_id is None
    assert "looking it up failed" in result.message
    assert "Could not look up the new draft" in caplog.text


# --- nc_mail_update_draft -------------------------------------------------------

_PLAIN_SOURCE = (
    "From: me@example.com\r\n"
    "Subject: Offer\r\n"
    "MIME-Version: 1.0\r\n"
    "Content-Type: text/plain; charset=UTF-8\r\n"
    "Content-Transfer-Encoding: quoted-printable\r\n"
    "\r\n"
    "Hello J=C3=BCrgen,\r\n"
    "the offer is attached.\r\n"
)


def _source(content_type: str, payload: str) -> str:
    return (
        "From: me@example.com\r\nSubject: Offer\r\nMIME-Version: 1.0\r\n"
        f"Content-Type: {content_type}\r\n\r\n{payload}"
    )


def _old_draft(**overrides) -> dict:
    """``get_message_body`` for draft 77, in Drafts mailbox 9 of account 1."""
    return {
        "databaseId": 77,
        "accountId": 1,
        "mailboxId": 9,
        "uid": 501,
        "subject": "Offer",
        "hasHtmlBody": False,
        "hasAiGeneratedHeader": True,
        "body": "display-ready, never reused",
        "to": [{"label": "Alice", "email": "alice@example.com"}],
        "cc": [],
        "bcc": [{"label": "audit@example.com", "email": "audit@example.com"}],
        "attachments": [
            {"id": "2", "fileName": "offer.pdf"},
            {"id": "3", "fileName": "terms.pdf"},
        ],
        "inlineAttachments": [],
        **overrides,
    }


@pytest.fixture
def old_draft(fake_mail):
    """Set ``fake_mail`` up with draft 77 and a Drafts listing that finds 88."""
    fake_mail.get_message_body.return_value = _old_draft()
    fake_mail.get_message_raw.return_value = _PLAIN_SOURCE
    fake_mail.list_accounts.return_value = [_drafts_account()]
    fake_mail.save_draft.return_value = _saved_with_attachments(
        "offer.pdf", "terms.pdf"
    )
    fake_mail.list_messages.side_effect = [
        [_listed(77, "Offer")],
        [_listed(88, "Offer"), _listed(77, "Offer")],
    ]
    return fake_mail


async def _update(mail_tools, **arguments):
    return await _call(mail_tools["nc_mail_update_draft"], **arguments)


async def test_update_draft_refuses_a_message_outside_drafts(mail_tools, old_draft):
    """The tool deletes the message it revises, so only drafts may be passed."""
    old_draft.get_message_body.return_value = _old_draft(mailboxId=3)  # INBOX
    kwargs = _validated(
        mail_tools["nc_mail_update_draft"], message_id=77, subject="Changed"
    )
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError) as exc_info:
        await update(ctx=ctx, **kwargs)

    message = str(exc_info.value)
    assert "not in the Drafts mailbox" in message
    assert "Nothing was changed" in message
    old_draft.save_draft.assert_not_awaited()
    old_draft.move_message.assert_not_awaited()


@pytest.mark.parametrize(
    "marker",
    [
        pytest.param({"hasAiGeneratedHeader": False}, id="user-written"),
        pytest.param({"hasAiGeneratedHeader": None}, id="mail-before-5.12"),
    ],
)
async def test_update_draft_refuses_a_draft_not_marked_ai_generated(
    mail_tools, old_draft, marker
):
    """mail.draft covers the drafts an assistant saved, not the user's own."""
    old_draft.get_message_body.return_value = _old_draft(**marker)
    kwargs = _validated(
        mail_tools["nc_mail_update_draft"], message_id=77, subject="Changed"
    )
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError) as exc_info:
        await update(ctx=ctx, **kwargs)

    message = str(exc_info.value)
    assert "not marked as AI-generated" in message
    assert "Nothing was changed" in message
    old_draft.get_message_raw.assert_not_awaited()
    old_draft.save_draft.assert_not_awaited()
    old_draft.move_message.assert_not_awaited()


@pytest.mark.parametrize(
    "account",
    [
        pytest.param(_drafts_account(draftsMailboxId=None), id="no-drafts-mailbox"),
        pytest.param(_drafts_account(id=2), id="account-not-listed"),
    ],
)
async def test_update_draft_refuses_when_drafts_cannot_be_verified(
    mail_tools, old_draft, account
):
    old_draft.list_accounts.return_value = [account]
    kwargs = _validated(mail_tools["nc_mail_update_draft"], message_id=77, subject="x")
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError, match="Nothing was changed"):
        await update(ctx=ctx, **kwargs)

    old_draft.save_draft.assert_not_awaited()
    old_draft.move_message.assert_not_awaited()


async def test_update_draft_reports_an_unknown_message(mail_tools, old_draft):
    """Mail answers 403 for an id it does not know."""
    request = httpx2.Request("GET", "http://test.local/apps/mail/api/messages/77/body")
    old_draft.get_message_body.side_effect = httpx2.HTTPStatusError(
        "403", request=request, response=httpx2.Response(403, request=request)
    )
    kwargs = _validated(mail_tools["nc_mail_update_draft"], message_id=77, subject="x")
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError, match="Message 77 not found"):
        await update(ctx=ctx, **kwargs)

    old_draft.move_message.assert_not_awaited()


async def test_update_draft_without_changes_is_an_error(mail_tools, old_draft):
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError, match="No changes given"):
        await update(message_id=77, ctx=ctx)

    assert old_draft.mock_calls == []


async def test_update_draft_saves_then_deletes_the_old_draft(mail_tools, old_draft):
    """Order matters: the old draft may only go once the new one is on IMAP."""
    result = await _update(mail_tools, message_id=77, subject="Offer v2")

    names = [c[0] for c in old_draft.mock_calls]
    assert names.index("save_draft") < names.index("move_message")
    old_draft.move_message.assert_awaited_once_with(77, 4)
    # DELETE would expunge a message that is already in Trash.
    old_draft.delete_message.assert_not_awaited()
    assert result.old_message_id == 77
    assert result.old_draft_deleted is True
    assert result.warnings == []
    assert result.subject == "Offer v2"
    assert result.message.endswith("Nothing was sent.")
    old_draft.send_message.assert_not_awaited()


async def test_update_draft_keeps_what_is_not_given(mail_tools, old_draft):
    """Body from the stored source, recipients and attachments from the draft."""
    await _update(mail_tools, message_id=77, subject="Offer v2")

    kwargs = old_draft.save_draft.await_args.kwargs
    assert kwargs["account_id"] == 1
    assert kwargs["subject"] == "Offer v2"
    # Decoded from quoted-printable, with LF line ends; not the display body.
    assert kwargs["body"] == "Hello Jürgen,\nthe offer is attached.\n"
    assert kwargs["is_html"] is False
    assert kwargs["to"] == [{"email": "alice@example.com", "label": "Alice"}]
    assert kwargs["cc"] is None
    assert kwargs["bcc"] == [{"email": "audit@example.com"}]
    assert kwargs["attachment_paths"] is None
    assert kwargs["copied_attachments"] == [
        {
            "type": "message-attachment",
            "mailboxId": 9,
            "uid": 501,
            "id": "2",
            "fileName": "offer.pdf",
        },
        {
            "type": "message-attachment",
            "mailboxId": 9,
            "uid": 501,
            "id": "3",
            "fileName": "terms.pdf",
        },
    ]


async def test_update_draft_removes_and_adds_attachments(
    mail_tools, fake_files, old_draft
):
    """Added paths go through the shared file check, which normalises them."""
    old_draft.save_draft.return_value = _saved_with_attachments(
        "offer.pdf", "invoice.pdf"
    )

    result = await _update(
        mail_tools,
        message_id=77,
        remove_attachments=["terms.pdf"],
        add_attachments=["Documents/invoice.pdf"],
    )

    kwargs = old_draft.save_draft.await_args.kwargs
    assert [s["fileName"] for s in kwargs["copied_attachments"]] == ["offer.pdf"]
    assert kwargs["attachment_paths"] == ["/Documents/invoice.pdf"]
    assert result.attachments == ["offer.pdf", "invoice.pdf"]


async def test_update_draft_needs_files_read_to_add_attachments(
    mail_tools, fake_files, old_draft, mocker
):
    """Attaching reads the file, so mail.draft alone must not be enough."""
    mocker.patch(
        "nextcloud_mcp_server.server.mail.check_scopes",
        return_value=(False, {"files.read"}),
    )
    with pytest.raises(MCPError, match="files.read"):
        await _update(
            mail_tools, message_id=77, add_attachments=["/Documents/invoice.pdf"]
        )

    fake_files.assert_not_awaited()
    old_draft.save_draft.assert_not_awaited()
    old_draft.move_message.assert_not_awaited()


async def test_update_draft_refuses_to_add_a_file_hidden_by_tag(
    mail_tools, old_draft, mocker
):
    """The real tag check runs here: a hidden file reads as not found.

    ``get_file_info`` does find the file, so only the policy can refuse it.
    """
    mocker.patch(
        "nextcloud_mcp_server.server.mail.get_file_access_policy",
        return_value=FileAccessPolicy(excluded={"Documents/secret.pdf"}),
    )
    client = await mail_module.get_client(_ctx())
    client.webdav.get_file_info = mocker.AsyncMock(
        return_value={"id": 9, "name": "secret.pdf", "is_directory": False}
    )

    with pytest.raises(MCPError, match="Cannot attach '/Documents/secret.pdf'"):
        await _update(
            mail_tools, message_id=77, add_attachments=["/Documents/secret.pdf"]
        )

    old_draft.save_draft.assert_not_awaited()
    old_draft.move_message.assert_not_awaited()


async def test_update_draft_without_new_files_needs_only_mail_draft(
    mail_tools, fake_files, old_draft, mocker
):
    """Carrying over the draft's own attachments reads nothing from Files."""
    check = mocker.patch(
        "nextcloud_mcp_server.server.mail.check_scopes",
        return_value=(False, {"files.read"}),
    )
    old_draft.save_draft.return_value = _saved_with_attachments(
        "offer.pdf", "terms.pdf"
    )

    result = await _update(mail_tools, message_id=77, subject="Offer v2")

    assert result.attachments == ["offer.pdf", "terms.pdf"]
    check.assert_not_called()
    fake_files.assert_not_awaited()
    fake_files.policy_builder.assert_not_awaited()
    required = mail_tools["nc_mail_update_draft"].fn._required_scopes
    assert list(required) == ["mail.draft"]


async def test_update_draft_refuses_an_unknown_attachment_to_remove(
    mail_tools, old_draft
):
    """A typo must not quietly keep the attachment the user wanted gone."""
    kwargs = _validated(
        mail_tools["nc_mail_update_draft"],
        message_id=77,
        remove_attachments=["term.pdf"],
    )
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError, match="no attachment named 'term.pdf'"):
        await update(ctx=ctx, **kwargs)

    old_draft.save_draft.assert_not_awaited()


async def test_update_draft_leaves_the_old_draft_when_attachments_go_missing(
    mail_tools, fake_files, old_draft
):
    """A carried-over attachment counts as much as an added file."""
    old_draft.save_draft.side_effect = AttachmentsDroppedError(
        ["offer.pdf", "terms.pdf", "/Documents/invoice.pdf"],
        ["offer.pdf", "invoice.pdf"],
    )

    with pytest.raises(MCPError) as exc_info:
        await _update(
            mail_tools, message_id=77, add_attachments=["/Documents/invoice.pdf"]
        )

    message = str(exc_info.value)
    assert "kept 2 of 3" in message
    assert "'terms.pdf'" in message
    assert "old draft is unchanged" in message
    old_draft.move_message.assert_not_awaited()


async def test_update_draft_keeps_the_old_draft_when_the_save_fails(
    mail_tools, old_draft
):
    old_draft.save_draft.side_effect = httpx2.ConnectError("boom")
    kwargs = _validated(mail_tools["nc_mail_update_draft"], message_id=77, body="new")
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError, match="Nothing was changed. Nothing was sent."):
        await update(ctx=ctx, **kwargs)

    old_draft.move_message.assert_not_awaited()


async def test_update_draft_warns_when_the_old_draft_cannot_be_deleted(
    mail_tools, old_draft
):
    """The revision is saved: report both drafts instead of failing."""
    request = httpx2.Request("POST", "http://test.local/apps/mail/api/messages/77/move")
    old_draft.move_message.side_effect = httpx2.HTTPStatusError(
        "500", request=request, response=httpx2.Response(500, request=request)
    )

    result = await _update(mail_tools, message_id=77, subject="Offer v2")

    assert result.success is True
    assert result.old_draft_deleted is False
    assert result.message_id is None  # the old subject no longer matches
    assert len(result.warnings) == 1
    assert "message_id 77" in result.warnings[0]
    assert "both drafts now exist" in result.warnings[0]
    assert "still there" in result.message


async def test_update_draft_without_a_trash_mailbox_keeps_both(mail_tools, old_draft):
    """Nowhere to move the old draft: say so, and never fall back to DELETE."""
    old_draft.list_accounts.return_value = [_drafts_account(trashMailboxId=None)]

    result = await _update(mail_tools, message_id=77, body="new text")

    assert result.old_draft_deleted is False
    assert "both drafts now exist" in result.warnings[0]
    old_draft.move_message.assert_not_awaited()
    old_draft.delete_message.assert_not_awaited()


async def test_update_draft_returns_the_new_id(mail_tools, old_draft):
    """The replaced draft is never taken for the new one, even with its subject."""
    result = await _update(mail_tools, message_id=77, body="new text")

    assert result.message_id == 88
    assert old_draft.list_messages.await_args.args == (9,)


async def test_update_draft_warning_names_both_ids(mail_tools, old_draft):
    request = httpx2.Request("POST", "http://test.local/apps/mail/api/messages/77/move")
    old_draft.move_message.side_effect = httpx2.HTTPStatusError(
        "500", request=request, response=httpx2.Response(500, request=request)
    )

    result = await _update(mail_tools, message_id=77, body="new text")

    assert "message_id 77" in result.warnings[0]
    assert "message_id 88" in result.warnings[0]


async def test_update_draft_reuses_a_stored_html_body(mail_tools, old_draft):
    """The HTML alternative is kept as stored, not the sanitized display body."""
    html_part = "<html><body><p>Hi <b>there</b></p></body></html>"
    old_draft.get_message_body.return_value = _old_draft(hasHtmlBody=True)
    old_draft.get_message_raw.return_value = _source(
        'multipart/alternative; boundary="b"',
        "--b\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\nHi there\r\n"
        f"--b\r\nContent-Type: text/html; charset=UTF-8\r\n\r\n{html_part}\r\n"
        "--b--\r\n",
    )

    await _update(mail_tools, message_id=77, subject="x")

    kwargs = old_draft.save_draft.await_args.kwargs
    assert kwargs["body"].strip() == html_part
    assert kwargs["is_html"] is True


async def test_update_draft_keeps_non_ascii_in_an_8bit_body(mail_tools, old_draft):
    """Mail stores UTF-8 drafts as 8bit; umlauts must survive the reuse."""
    old_draft.get_message_body.return_value = _old_draft()
    old_draft.get_message_raw.return_value = (
        "From: me@example.com\r\nSubject: Offer\r\nMIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n"
        "Content-Transfer-Encoding: 8bit\r\n\r\nBitte löschen, Grüße\r\n"
    )

    await _update(mail_tools, message_id=77, subject="x")

    kwargs = old_draft.save_draft.await_args.kwargs
    assert kwargs["body"].strip() == "Bitte löschen, Grüße"
    assert "�" not in kwargs["body"]


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        pytest.param(None, "no source", id="no-source"),
        pytest.param(
            _source("text/plain; charset=UTF-8; format=flowed", "soft \r\nbreak\r\n"),
            "format=flowed",
            id="flowed",
        ),
        pytest.param(
            _source("text/html; charset=UTF-8", '<img src="cid:logo@x">'),
            "inline images",
            id="cid",
        ),
        pytest.param(
            _source("application/pkcs7-mime; smime-type=enveloped-data", "AAAA"),
            "no plain-text or HTML body",
            id="encrypted",
        ),
    ],
)
async def test_update_draft_refuses_a_body_it_cannot_keep(
    mail_tools, old_draft, source, reason
):
    """Without ``body``, a draft whose stored body would not survive is refused."""
    old_draft.get_message_raw.return_value = source
    kwargs = _validated(mail_tools["nc_mail_update_draft"], message_id=77, subject="x")
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError) as exc_info:
        await update(ctx=ctx, **kwargs)

    message = str(exc_info.value)
    assert reason in message
    assert "Pass body" in message
    old_draft.save_draft.assert_not_awaited()
    old_draft.move_message.assert_not_awaited()


async def test_update_draft_with_a_new_body_skips_the_source(mail_tools, old_draft):
    """A given body keeps the draft's format: plain text is converted for HTML."""
    old_draft.get_message_body.return_value = _old_draft(hasHtmlBody=True)

    await _update(mail_tools, message_id=77, body="a & b\nc")

    old_draft.get_message_raw.assert_not_awaited()
    kwargs = old_draft.save_draft.await_args.kwargs
    assert kwargs["body"] == "a &amp; b<br>c"
    assert kwargs["is_html"] is True


async def test_update_draft_refuses_a_format_change_without_a_body(
    mail_tools, old_draft
):
    kwargs = _validated(mail_tools["nc_mail_update_draft"], message_id=77, is_html=True)
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError, match="is_html differs"):
        await update(ctx=ctx, **kwargs)

    old_draft.save_draft.assert_not_awaited()


async def test_update_draft_appends_the_signature_only_on_request(
    mail_tools, old_draft
):
    await _update(mail_tools, message_id=77, body="Hi")
    assert old_draft.save_draft.await_args.kwargs["body"] == "Hi"

    old_draft.list_messages.side_effect = None
    old_draft.list_messages.return_value = []
    await _update(mail_tools, message_id=77, body="Hi", include_signature=True)
    assert old_draft.save_draft.await_args.kwargs["body"] == "Hi\n\n-- \nMe"


async def test_update_draft_warns_about_dropped_inline_images(mail_tools, old_draft):
    old_draft.get_message_body.return_value = _old_draft(
        hasHtmlBody=True, inlineAttachments=[{"id": "4", "fileName": "logo.png"}]
    )

    result = await _update(mail_tools, message_id=77, body="<p>new</p>")

    assert any("inline image" in w for w in result.warnings)
    specs = old_draft.save_draft.await_args.kwargs["copied_attachments"]
    assert "logo.png" not in [s["fileName"] for s in specs]


def test_update_draft_annotations_and_description(mail_tools):
    """It replaces a draft (destructive) and cannot be retried with the same id."""
    tool = mail_tools["nc_mail_update_draft"]

    assert tool.title == "Update Mail Draft"
    assert tool.annotations.read_only_hint is not True
    assert tool.annotations.destructive_hint is True
    assert tool.annotations.idempotent_hint is False
    assert tool.annotations.open_world_hint is True
    assert "WITHOUT sending" in tool.description


def test_update_draft_has_no_ai_marker_parameter(mail_tools):
    params = mail_tools["nc_mail_update_draft"].parameters["properties"]
    assert not any("ai" in name.split("_") for name in params)
