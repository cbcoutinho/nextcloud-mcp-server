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
from nextcloud_client.mail import DraftAttachmentsMissing, InvalidSearchFilter
from pydantic import ValidationError

from nextcloud_mcp_server.models.auth import ALL_SUPPORTED_SCOPES
from nextcloud_mcp_server.models.mail import (
    MailActionResponse,
    MailTagResponse,
    SaveDraftResponse,
)
from nextcloud_mcp_server.server import AVAILABLE_APPS
from nextcloud_mcp_server.server.mail import configure_mail_tools
from nextcloud_mcp_server.server.semantic import configure_semantic_tools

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
    client = SimpleNamespace(mail=mail)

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


async def test_move_and_delete_return_typed_responses(mail_tools, fake_mail):
    moved = await mail_tools["nc_mail_move_message"].fn(42, 9, _ctx())
    deleted = await mail_tools["nc_mail_delete_message"].fn(42, _ctx())

    assert isinstance(moved, MailActionResponse)
    assert isinstance(deleted, MailActionResponse)
    fake_mail.move_message.assert_awaited_once_with(42, 9)
    fake_mail.delete_message.assert_awaited_once_with(42)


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
    """Every scope a tool requires must be in ALL_SUPPORTED_SCOPES.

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
    assert required <= ALL_SUPPORTED_SCOPES, (
        f"scopes used by tools but not grantable: {sorted(required - ALL_SUPPORTED_SCOPES)}"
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
        attachments=None,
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
        attachments=None,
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


async def test_save_draft_attaches_files_by_path(mail_tools, fake_mail):
    """Files paths become Mail's ``cloud`` attachments, resolved from the Files root."""
    fake_mail.save_draft.return_value = _saved_with_attachments("a.pdf", "b.png")

    result = await _call(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="s",
        body="b",
        attachments=["/Documents/a.pdf", "Photos/b.png"],
    )

    assert fake_mail.save_draft.await_args.kwargs["attachments"] == [
        {"type": "cloud", "fileName": "/Documents/a.pdf"},
        {"type": "cloud", "fileName": "Photos/b.png"},
    ]
    assert result.attachments == ["a.pdf", "b.png"]


def test_save_draft_rejects_an_empty_attachment_path(mail_tools):
    with pytest.raises(ValidationError):
        _validated(
            mail_tools["nc_mail_save_draft"],
            account_id=1,
            to=[],
            subject="s",
            body="b",
            attachments=[""],
        )


async def test_save_draft_names_the_files_mail_left_out(mail_tools, fake_mail):
    """Mail drops an unreadable file silently; the tool must not."""
    fake_mail.save_draft.side_effect = DraftAttachmentsMissing(["/missing.pdf"])
    kwargs = _validated(
        mail_tools["nc_mail_save_draft"],
        account_id=1,
        to=[],
        subject="s",
        body="b",
        attachments=["/ok.pdf", "/missing.pdf"],
    )
    save_draft = mail_tools["nc_mail_save_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError) as exc_info:
        await save_draft(ctx=ctx, **kwargs)

    message = str(exc_info.value)
    assert "'/missing.pdf'" in message
    assert "'/ok.pdf'" not in message
    assert "discarded" in message
    assert "Nothing was sent" in message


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
    old_draft.delete_message.assert_not_awaited()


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
    old_draft.delete_message.assert_not_awaited()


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
    old_draft.delete_message.assert_not_awaited()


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

    old_draft.delete_message.assert_not_awaited()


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
    assert names.index("save_draft") < names.index("delete_message")
    old_draft.delete_message.assert_awaited_once_with(77)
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
    assert kwargs["attachments"] == [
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


async def test_update_draft_removes_and_adds_attachments(mail_tools, old_draft):
    old_draft.save_draft.return_value = _saved_with_attachments("offer.pdf", "new.pdf")

    result = await _update(
        mail_tools,
        message_id=77,
        remove_attachments=["terms.pdf"],
        add_attachments=["/Documents/new.pdf"],
    )

    specs = old_draft.save_draft.await_args.kwargs["attachments"]
    assert [(s["type"], s["fileName"]) for s in specs] == [
        ("message-attachment", "offer.pdf"),
        ("cloud", "/Documents/new.pdf"),
    ]
    assert result.attachments == ["offer.pdf", "new.pdf"]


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
    mail_tools, old_draft
):
    old_draft.save_draft.side_effect = DraftAttachmentsMissing(["/gone.pdf"])
    kwargs = _validated(
        mail_tools["nc_mail_update_draft"],
        message_id=77,
        add_attachments=["/gone.pdf"],
    )
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError) as exc_info:
        await update(ctx=ctx, **kwargs)

    message = str(exc_info.value)
    assert "'/gone.pdf'" in message
    assert "old draft is unchanged" in message
    old_draft.delete_message.assert_not_awaited()


async def test_update_draft_keeps_the_old_draft_when_the_save_fails(
    mail_tools, old_draft
):
    old_draft.save_draft.side_effect = httpx2.ConnectError("boom")
    kwargs = _validated(mail_tools["nc_mail_update_draft"], message_id=77, body="new")
    update = mail_tools["nc_mail_update_draft"].fn
    ctx = _ctx()
    with pytest.raises(MCPError, match="Nothing was changed. Nothing was sent."):
        await update(ctx=ctx, **kwargs)

    old_draft.delete_message.assert_not_awaited()


async def test_update_draft_warns_when_the_old_draft_cannot_be_deleted(
    mail_tools, old_draft
):
    """The revision is saved: report both drafts instead of failing."""
    request = httpx2.Request("DELETE", "http://test.local/apps/mail/api/messages/77")
    old_draft.delete_message.side_effect = httpx2.HTTPStatusError(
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


async def test_update_draft_returns_the_new_id(mail_tools, old_draft):
    """The replaced draft is never taken for the new one, even with its subject."""
    result = await _update(mail_tools, message_id=77, body="new text")

    assert result.message_id == 88
    assert old_draft.list_messages.await_args.args == (9,)


async def test_update_draft_warning_names_both_ids(mail_tools, old_draft):
    request = httpx2.Request("DELETE", "http://test.local/apps/mail/api/messages/77")
    old_draft.delete_message.side_effect = httpx2.HTTPStatusError(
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
    old_draft.delete_message.assert_not_awaited()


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
    specs = old_draft.save_draft.await_args.kwargs["attachments"]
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


# --- nc_mail_send_draft -----------------------------------------------------


def _confirmed(**overrides) -> dict:
    """Arguments that match draft 77 (see ``_old_draft``)."""
    return {
        "message_id": 77,
        "to": ["alice@example.com"],
        "bcc": ["audit@example.com"],
        "subject": "Offer",
        "attachments": ["offer.pdf", "terms.pdf"],
        **overrides,
    }


@pytest.fixture
def sendable_draft(old_draft):
    old_draft.send_message.return_value = {
        "success": True,
        "outbox_id": 5,
        "attachments": ["offer.pdf", "terms.pdf"],
    }
    return old_draft


async def test_send_draft_sends_the_draft_as_stored(mail_tools, sendable_draft):
    result = await _call(mail_tools["nc_mail_send_draft"], **_confirmed())

    kwargs = sendable_draft.send_message.await_args.kwargs
    assert kwargs["to"] == [{"email": "alice@example.com", "label": "Alice"}]
    assert kwargs["bcc"] == [{"email": "audit@example.com"}]
    assert kwargs["subject"] == "Offer"
    assert kwargs["is_html"] is False
    assert "the offer is attached." in kwargs["body"]
    assert [a["id"] for a in kwargs["attachments"]] == ["2", "3"]
    assert kwargs["references"] is None
    sendable_draft.delete_message.assert_awaited_once_with(77)
    assert result.draft_deleted is True
    assert result.attachments == ["offer.pdf", "terms.pdf"]


@pytest.mark.parametrize(
    "override",
    [
        {"to": ["mallory@example.com"]},
        {"subject": "Other"},
        {"attachments": ["offer.pdf"]},
        {"bcc": None},
    ],
)
async def test_send_draft_refuses_when_confirmation_differs(
    mail_tools, sendable_draft, override
):
    with pytest.raises(MCPError, match="not what was confirmed"):
        await _call(mail_tools["nc_mail_send_draft"], **_confirmed(**override))
    sendable_draft.send_message.assert_not_awaited()
    sendable_draft.delete_message.assert_not_awaited()


async def test_send_draft_refuses_a_message_outside_drafts(mail_tools, sendable_draft):
    sendable_draft.get_message_body.return_value = _old_draft(mailboxId=3)
    with pytest.raises(MCPError, match="only sends drafts"):
        await _call(mail_tools["nc_mail_send_draft"], **_confirmed())
    sendable_draft.send_message.assert_not_awaited()


@pytest.mark.parametrize(
    "marker",
    [
        pytest.param({"hasAiGeneratedHeader": False}, id="user-written"),
        pytest.param({"hasAiGeneratedHeader": None}, id="mail-before-5.12"),
    ],
)
async def test_send_draft_refuses_a_draft_not_marked_ai_generated(
    mail_tools, sendable_draft, marker
):
    """Like nc_mail_update_draft, sending covers only drafts an assistant saved."""
    sendable_draft.get_message_body.return_value = _old_draft(**marker)
    with pytest.raises(MCPError) as exc_info:
        await _call(mail_tools["nc_mail_send_draft"], **_confirmed())
    message = str(exc_info.value)
    assert "not marked as AI-generated" in message
    assert "only sends drafts an assistant saved" in message
    sendable_draft.send_message.assert_not_awaited()
    sendable_draft.delete_message.assert_not_awaited()


async def test_send_draft_threads_a_reply(mail_tools, sendable_draft):
    sendable_draft.get_message.return_value = {"messageId": "<orig@example.com>"}
    result = await _call(
        mail_tools["nc_mail_send_draft"],
        **_confirmed(in_reply_to_message_id=12),
    )
    sendable_draft.get_message.assert_awaited_once_with(12)
    assert (
        sendable_draft.send_message.await_args.kwargs["references"]
        == "<orig@example.com>"
    )
    assert result.in_reply_to == "<orig@example.com>"


async def test_send_draft_missing_attachment_keeps_the_draft(
    mail_tools, sendable_draft
):
    sendable_draft.send_message.side_effect = DraftAttachmentsMissing(["terms.pdf"])
    with pytest.raises(MCPError, match="Nothing was sent"):
        await _call(mail_tools["nc_mail_send_draft"], **_confirmed())
    sendable_draft.delete_message.assert_not_awaited()


async def test_send_draft_network_error_is_reported_as_unknown(
    mail_tools, sendable_draft
):
    sendable_draft.send_message.side_effect = httpx2.ReadTimeout("slow")
    with pytest.raises(MCPError, match="unknown whether the message was sent"):
        await _call(mail_tools["nc_mail_send_draft"], **_confirmed())
    sendable_draft.delete_message.assert_not_awaited()


async def test_send_draft_reports_a_draft_it_could_not_remove(
    mail_tools, sendable_draft
):
    sendable_draft.delete_message.side_effect = httpx2.ConnectError("down")
    result = await _call(mail_tools["nc_mail_send_draft"], **_confirmed())
    assert result.draft_deleted is False
    assert any("not be removed" in w for w in result.warnings)


def test_send_draft_requires_the_send_scope(mail_tools):
    assert list(mail_tools["nc_mail_send_draft"].fn._required_scopes) == ["mail.send"]


async def test_send_message_attaches_files(mail_tools, fake_mail):
    fake_mail.send_message.return_value = {"attachments": ["a.pdf"]}
    result = await _call(
        mail_tools["nc_mail_send_message"],
        account_id=5,
        to=[{"email": "joyce@example.com"}],
        subject="Hi",
        body="See attached.",
        include_signature=False,
        attachments=["/Docs/a.pdf"],
    )
    assert fake_mail.send_message.await_args.kwargs["attachments"] == [
        {"type": "cloud", "fileName": "/Docs/a.pdf"}
    ]
    assert result.attachments == ["a.pdf"]


async def test_send_message_missing_attachment_reports_nothing_sent(
    mail_tools, fake_mail
):
    fake_mail.send_message.side_effect = DraftAttachmentsMissing(["a.pdf"])
    with pytest.raises(MCPError, match="Nothing was sent"):
        await _call(
            mail_tools["nc_mail_send_message"],
            account_id=5,
            to=[{"email": "joyce@example.com"}],
            subject="Hi",
            body="x",
            include_signature=False,
            attachments=["/Docs/a.pdf"],
        )
