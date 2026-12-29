"""Unit tests for MailClient API methods.

Mail 5.x exposes two route families (see ``~/Software/mail/appinfo/routes.php``
and the module docstring of ``client/mail.py``):

- **Direct REST resource routes** under ``/apps/mail/api`` — ``/accounts``,
  ``/mailboxes``, ``/messages``, ``/messages/{id}/attachment/{id}``, ``/outbox``
  — return plain JSON or raw bytes and are CSRF-exempt via the
  ``OCS-APIRequest: true`` header (no ``requesttoken`` round-trip needed). These
  bare ``/apps/...`` paths are normalised to ``/index.php/apps/...`` by
  ``BaseNextcloudClient._resolve_url`` inside ``MailClient._make_request`` (which
  the assertions below capture pre-normalisation, since ``_make_request`` is
  mocked).
- **OCS routes** under ``/ocs/v2.php/apps/mail`` — ``/message/{id}`` and
  ``/message/{id}/raw`` — return the standard OCS envelope and work with Basic
  Auth alone. (Attachment downloads use the direct ``/api/messages/{id}/attachment/{id}``
  route, which returns raw file bytes; the OCS attachment route is unreliable —
  see GH #989.)

The ``_api_*`` tests therefore feed plain JSON; the OCS tests feed an enveloped
payload. Shapes are the real ones verified against a live Mail 5.x backend via
the GreenMail integration suite.
"""

import base64
import json
import logging
import string
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from nextcloud_client.http import nextcloud_httpx_client
from nextcloud_client.mail import (
    AttachmentsDroppedError,
    InvalidSearchFilter,
    MailboxNotCachedError,
    MailClient,
    message_attachment,
    normalize_date_bounds,
)
from nextcloud_client.mail import _ocs_response as _unwrap_ocs

from tests.client.conftest import create_mock_response
from tests.strategies import comparable_json_values, json_values

logger = logging.getLogger(__name__)

# Mark all tests in this module as unit tests
pytestmark = pytest.mark.unit


def _ocs_response(data: Any, status_code: int = 200) -> httpx2.Response:
    """Wrap a payload in the standard OCS envelope (for OCS-route tests)."""
    return create_mock_response(
        status_code=status_code,
        json_data={
            "ocs": {
                "meta": {"status": "ok", "statuscode": status_code, "message": "OK"},
                "data": data,
            }
        },
    )


async def test_list_accounts_unwraps_direct_payload(mocker):
    """list_accounts returns the plain JSON list from the direct REST route.

    Mail 5.x's ``/api/accounts`` returns the address as ``emailAddress`` (the
    real shape verified against a live backend); the client returns the raw
    dicts and the server layer maps them onto ``MailAccount``.
    """
    mock_response = create_mock_response(
        json_data=[
            {"id": 1, "emailAddress": "alice@example.com", "isDelegated": False},
            {"id": 2, "emailAddress": "bob@example.com", "isDelegated": False},
        ]
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    client = MailClient(mock_client, "testuser")
    accounts = await client.list_accounts()

    assert len(accounts) == 2
    assert accounts[0]["id"] == 1
    assert accounts[0]["emailAddress"] == "alice@example.com"

    # Direct resource route; CSRF-exempt via the client-wide OCS-APIRequest
    # header (no token).
    args, kwargs = mock_make_request.call_args
    assert args == ("GET", "/apps/mail/api/accounts")
    assert "requesttoken" not in kwargs["headers"]


async def test_get_mailboxes_unwraps_account_envelope(mocker):
    """get_mailboxes unwraps the ``{...,"mailboxes":[...]}`` account envelope.

    Mail 5.x's ``/api/mailboxes`` returns the folders nested under a
    ``mailboxes`` key (not a bare list); the client must unwrap them.
    """
    mock_response = create_mock_response(
        json_data={
            "id": 1,
            "email": "alice@example.com",
            "delimiter": ".",
            "mailboxes": [
                {
                    "databaseId": 10,
                    "id": "SU5CT1g=",
                    "name": "INBOX",
                    "displayName": "INBOX",
                    "accountId": 1,
                    "specialUse": ["inbox"],
                    "unread": 3,
                }
            ],
        }
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    client = MailClient(mock_client, "testuser")
    mailboxes = await client.get_mailboxes(account_id=1)

    assert len(mailboxes) == 1
    assert mailboxes[0]["databaseId"] == 10
    assert mailboxes[0]["specialUse"] == ["inbox"]

    args, kwargs = mock_make_request.call_args
    assert args == ("GET", "/apps/mail/api/mailboxes")
    assert kwargs["params"]["accountId"] == 1


async def test_list_messages_builds_params(mocker):
    """list_messages forwards mailboxId/limit/cursor/filter/view query params."""
    mock_response = create_mock_response(
        json_data=[
            {
                "databaseId": 100,
                "subject": "Hello",
                "dateInt": 1700000000,
                "from": [{"label": "Alice", "email": "alice@example.com"}],
                "to": [{"label": "Bob", "email": "bob@example.com"}],
                "mailboxId": 10,
            }
        ]
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    client = MailClient(mock_client, "testuser")
    messages = await client.list_messages(
        10, cursor=42, search_filter="hello", limit=50, view="threaded"
    )

    assert len(messages) == 1
    assert messages[0]["databaseId"] == 100

    args, kwargs = mock_make_request.call_args
    assert args == ("GET", "/apps/mail/api/messages")
    assert kwargs["params"]["mailboxId"] == 10
    assert kwargs["params"]["limit"] == 50
    assert kwargs["params"]["cursor"] == 42
    assert kwargs["params"]["filter"] == "hello"
    assert kwargs["params"]["view"] == "threaded"


@st.composite
def iso_bounds(draw):
    """An ISO datetime in any offset, paired with its Unix seconds."""
    moment = draw(
        st.datetimes(
            min_value=datetime(1971, 1, 1),
            max_value=datetime(2100, 1, 1),
            timezones=st.none() | st.timezones(),
        )
    ).replace(microsecond=0)
    aware = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return moment.isoformat(), str(int(aware.timestamp()))


@given(iso_bounds(), st.sampled_from(["start", "end"]))
def test_normalize_date_bounds_converts_iso_datetimes(bound, token):
    """GH #1876: Mail binds start:/end: as integers, so ISO must become epoch."""
    iso, epoch = bound
    assert normalize_date_bounds(f"is:unread {token}:{iso} from:alice") == (
        f"is:unread {token}:{epoch} from:alice"
    )


@pytest.mark.parametrize(
    ("given_filter", "expected"),
    [
        ("start:1793491200 end:1794268800", "start:1793491200 end:1794268800"),
        ("start:2026-11-01", "start:1793491200"),
        ("end:2026-11-01", "end:1793577599"),  # bare end date includes the day
        ("start:2026-11-01T00:00:00Z", "start:1793491200"),
        ("subject:restart:now from:x", "subject:restart:now from:x"),
    ],
)
def test_normalize_date_bounds_examples(given_filter, expected):
    assert normalize_date_bounds(given_filter) == expected


@pytest.mark.parametrize("value", ["yesterday", "٣"])  # Arabic-Indic 3
def test_normalize_date_bounds_rejects_garbage(value):
    with pytest.raises(InvalidSearchFilter, match="start: expects"):
        normalize_date_bounds(f"start:{value}")


async def test_list_messages_sends_epoch_for_iso_bounds(mocker):
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=create_mock_response(json_data=[])
    )
    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.list_messages(10, search_filter="start:2026-11-01")

    assert mock_make_request.call_args.kwargs["params"]["filter"] == "start:1793491200"


async def test_list_messages_omits_optional_params(mocker):
    """Optional params are omitted when not supplied; mailboxId/limit always present."""
    mock_response = create_mock_response(json_data=[])
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    client = MailClient(mock_client, "testuser")
    await client.list_messages(10)

    _, kwargs = mock_make_request.call_args
    params = kwargs["params"]
    assert params["mailboxId"] == 10
    assert params["limit"] == 20  # default
    assert "cursor" not in params
    assert "filter" not in params
    assert "view" not in params


def _http_error(status_code: int, body: dict | None = None) -> httpx2.HTTPStatusError:
    response = create_mock_response(status_code=status_code, json_data=body or {})
    return httpx2.HTTPStatusError("err", request=response.request, response=response)


# What Mail's ErrorMiddleware returns for an uncached mailbox (JsonResponse::failWith).
_NOT_CACHED_BODY = {
    "status": "fail",
    "data": {
        "message": "mailbox 2 is not cached",
        "type": "OCA\\Mail\\Exception\\MailboxNotCachedException",
    },
}


async def test_list_messages_syncs_uncached_mailbox_and_retries(mocker):
    """A 400 (MailboxNotCachedException, GH #1636) triggers an initial sync —
    repeated while Mail answers 202 — then one retry of the listing."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            _http_error(400, _NOT_CACHED_BODY),
            create_mock_response(status_code=202, json_data={}),
            create_mock_response(status_code=200, json_data={}),
            create_mock_response(json_data=[{"databaseId": 7}]),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    messages = await client.list_messages(2)

    assert messages == [{"databaseId": 7}]
    calls = [c.args for c in mock_make_request.call_args_list]
    assert calls == [
        ("GET", "/apps/mail/api/messages"),
        ("POST", "/apps/mail/api/mailboxes/2/sync"),
        ("POST", "/apps/mail/api/mailboxes/2/sync"),
        ("GET", "/apps/mail/api/messages"),
    ]
    assert mock_make_request.call_args_list[1].kwargs["json"] == {"init": True}


@pytest.mark.parametrize(
    "error",
    [
        _http_error(403),
        # A 400 for anything else (bad filter/cursor) must not trigger a sync.
        _http_error(400, {"status": "fail", "data": {"message": "bad filter"}}),
    ],
)
async def test_list_messages_other_errors_are_not_retried(mocker, error):
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", side_effect=error
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.HTTPStatusError):
        await client.list_messages(2)
    assert mock_make_request.call_count == 1


async def test_sync_mailbox_stops_after_max_rounds(mocker):
    """A sync that never completes (always 202) is bounded, not an endless loop."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(status_code=202, json_data={}),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.sync_mailbox(2, max_rounds=3)
    assert mock_make_request.call_count == 3


async def test_list_messages_can_leave_the_initial_sync_to_the_caller(mocker):
    """sync_if_uncached=False raises instead of syncing, so the caller can run
    the initial sync under its own time budget."""
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", side_effect=_http_error(400, _NOT_CACHED_BODY)
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(MailboxNotCachedError) as exc_info:
        await client.list_messages(2, sync_if_uncached=False)

    assert exc_info.value.mailbox_id == 2
    assert mock_make_request.call_count == 1


async def test_sync_mailbox_reports_completion(mocker):
    mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            create_mock_response(status_code=202, json_data={}),
            create_mock_response(status_code=200, json_data={}),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    assert await client.sync_mailbox(2) is True


async def test_sync_mailbox_bounds_each_round_by_the_deadline(mocker):
    """With a deadline, every round waits at most for what is left of it, and
    a timeout ends the sync as incomplete instead of raising."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            create_mock_response(status_code=202, json_data={}),
            httpx2.ReadTimeout("slow"),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    assert await client.sync_mailbox(2, deadline=5.0) is False

    timeouts = [c.kwargs["timeout"] for c in mock_make_request.call_args_list]
    assert len(timeouts) == 2
    assert all(0 < t <= 5.0 for t in timeouts)
    assert timeouts[1] <= timeouts[0]


async def test_sync_mailbox_starts_no_round_after_the_deadline(mocker):
    mock_make_request = mocker.patch.object(MailClient, "_make_request")

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    assert await client.sync_mailbox(2, deadline=0) is False
    mock_make_request.assert_not_called()


async def test_sync_mailbox_without_deadline_raises_timeouts(mocker):
    """Without a deadline the old behaviour stays: a timeout is an error."""
    mocker.patch.object(
        MailClient, "_make_request", side_effect=httpx2.ReadTimeout("slow")
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.TimeoutException):
        await client.sync_mailbox(2)


@pytest.fixture
def clock(mocker):
    """A clock that only sleeping moves, so waiting for a lock takes no time."""
    now = [1000.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    # Replace the module's names, not the functions: the event loop uses them too.
    mocker.patch(
        "nextcloud_client.mail.time", SimpleNamespace(monotonic=lambda: now[0])
    )
    mocker.patch("nextcloud_client.mail.anyio", SimpleNamespace(sleep=sleep))
    return now


async def test_list_messages_waits_for_a_locked_mailbox(mocker, clock):
    """Mail answers 409 while another sync holds the mailbox, even for a
    cached one. The listing is repeated until the lock is gone."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            _http_error(409),
            _http_error(409),
            create_mock_response(json_data=[{"databaseId": 7}]),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    assert await client.list_messages(2, lock_wait=5.0) == [{"databaseId": 7}]
    assert mock_make_request.call_count == 3


@pytest.mark.parametrize("lock_wait", [0, 5.0])
async def test_list_messages_gives_up_on_a_mailbox_that_stays_locked(
    mocker, clock, lock_wait
):
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", side_effect=_http_error(409)
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        await client.list_messages(2, lock_wait=lock_wait)

    assert exc_info.value.response.status_code == 409
    assert clock[0] - 1000.0 <= lock_wait
    assert (mock_make_request.call_count > 1) is (lock_wait > 0)


async def test_list_messages_waits_for_a_lock_around_the_initial_sync(mocker, clock):
    """An uncached mailbox another process starts to load: the sync and the
    listing after it can both meet the lock."""
    mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            _http_error(400, _NOT_CACHED_BODY),
            _http_error(409),
            create_mock_response(json_data={}),
            _http_error(409),
            create_mock_response(json_data=[{"databaseId": 7}]),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    assert await client.list_messages(2, lock_wait=5.0) == [{"databaseId": 7}]


async def test_sync_mailbox_spends_its_deadline_on_a_lock(mocker, clock):
    """A mailbox locked for the whole budget is an incomplete sync, and no
    request is sent without time left for it."""
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", side_effect=_http_error(409)
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    assert await client.sync_mailbox(2, deadline=5.0) is False

    assert mock_make_request.call_count > 1
    assert all(c.kwargs["timeout"] > 0 for c in mock_make_request.call_args_list)
    assert clock[0] - 1000.0 <= 5.0


async def test_sync_mailbox_without_deadline_raises_when_it_stays_locked(mocker, clock):
    mocker.patch.object(MailClient, "_make_request", side_effect=_http_error(409))

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.HTTPStatusError):
        await client.sync_mailbox(2, lock_wait=5.0)


async def test_sync_mailbox_lock_waits_do_not_use_up_the_rounds(mocker, clock):
    mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            _http_error(409),
            _http_error(409),
            create_mock_response(status_code=202, json_data={}),
            create_mock_response(json_data={}),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    assert await client.sync_mailbox(2, max_rounds=2, lock_wait=5.0) is True


async def test_sync_mailbox_changes_sends_what_the_web_ui_sends(mocker):
    """An incremental sync (init=false) with the ids of the known messages,
    so Mail can also drop the ones that vanished."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(json_data={"newMessages": []}),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    result = await client.sync_mailbox_changes(16, [7, 9], deadline=5.0)

    assert result == "synced"
    call = mock_make_request.call_args
    assert call.args == ("POST", "/apps/mail/api/mailboxes/16/sync")
    assert call.kwargs["json"] == {"ids": [7, 9], "init": False}
    assert call.kwargs["timeout"] == 5.0


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx2.ReadTimeout("slow"), "timed_out"),
        # MailboxLockedException: another sync holds the mailbox.
        (_http_error(409), "busy"),
        # MailboxNotCachedException on the sync route.
        (_http_error(428), "not_cached"),
    ],
)
async def test_sync_mailbox_changes_reports_why_it_did_not_sync(
    mocker, error, expected
):
    mocker.patch.object(MailClient, "_make_request", side_effect=error)

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    assert await client.sync_mailbox_changes(16, [], deadline=5.0) == expected


async def test_sync_mailbox_changes_raises_other_failures(mocker):
    mocker.patch.object(MailClient, "_make_request", side_effect=_http_error(403))

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.HTTPStatusError):
        await client.sync_mailbox_changes(16, [], deadline=5.0)


async def test_get_message_unwraps_full_message(mocker):
    """get_message returns the full message dict from the OCS route."""
    mock_response = _ocs_response(
        {
            "id": 100,
            "subject": "Hello",
            "hasHtmlBody": True,
            "body": "<p>Hi there</p>",
            "from": [{"label": "Alice", "email": "alice@example.com"}],
            "attachments": [
                {
                    "id": "1.2",
                    "fileName": "doc.pdf",
                    "mime": "application/pdf",
                    "size": 1024,
                }
            ],
        }
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    client = MailClient(mock_client, "testuser")
    message = await client.get_message(100)

    assert message["id"] == 100
    assert message["hasHtmlBody"] is True
    assert message["attachments"][0]["fileName"] == "doc.pdf"

    args, _ = mock_make_request.call_args
    assert args == ("GET", "/ocs/v2.php/apps/mail/message/100")


async def test_get_attachment_returns_base64_bytes(mocker):
    """get_attachment fetches the direct route and base64-encodes the raw bytes.

    The filename is recovered from the Content-Disposition header, the mime from
    Content-Type, and the size from the byte length (GH #989).
    """
    raw = b"%PDF-1.4 fake pdf bytes"
    mock_response = create_mock_response(
        content=raw,
        headers={
            "content-type": "application/pdf; charset=binary",
            "content-disposition": 'attachment; filename="doc.pdf"',
        },
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    client = MailClient(mock_client, "testuser")
    attachment = await client.get_attachment(100, "1.2")

    assert attachment["name"] == "doc.pdf"
    assert attachment["mime"] == "application/pdf"
    assert attachment["size"] == len(raw)
    assert attachment["content"] == base64.b64encode(raw).decode("ascii")
    assert base64.b64decode(attachment["content"]) == raw

    args, _ = mock_make_request.call_args
    assert args == ("GET", "/apps/mail/api/messages/100/attachment/1.2")


async def test_get_attachment_synthesizes_name_without_disposition(mocker):
    """Without a Content-Disposition filename, a synthetic name is used."""
    mock_response = create_mock_response(
        content=b"data",
        headers={"content-type": "application/octet-stream"},
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mocker.patch.object(MailClient, "_make_request", return_value=mock_response)

    client = MailClient(mock_client, "testuser")
    attachment = await client.get_attachment(100, "1.2")

    assert attachment["name"] == "attachment_100_1.2"
    assert attachment["mime"] == "application/octet-stream"


async def test_get_attachment_url_encodes_attachment_id(mocker):
    """A traversal-style attachment_id is percent-encoded in the URL path."""
    mock_response = create_mock_response(content=b"y")
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    client = MailClient(mock_client, "testuser")
    await client.get_attachment(100, "../../evil")

    args, _ = mock_make_request.call_args
    # The "/" and ".." are encoded, so they can't escape the attachment path.
    assert args == (
        "GET",
        "/apps/mail/api/messages/100/attachment/..%2F..%2Fevil",
    )


async def test_download_attachment_returns_raw_bytes_mime_and_name(mocker):
    """download_attachment hands back the bytes untouched (no base64), the mime
    without its parameters, and the filename from Content-Disposition."""
    raw = b"\xff\xd8\xff\xe0 not really a jpeg"
    mock_response = create_mock_response(
        content=raw,
        headers={
            "content-type": "image/jpeg; charset=binary",
            "content-disposition": 'attachment; filename="photo.jpg"',
        },
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    client = MailClient(mock_client, "testuser")
    content, mime, name = await client.download_attachment(100, "1.2")

    assert content == raw
    assert mime == "image/jpeg"
    assert name == "photo.jpg"

    args, _ = mock_make_request.call_args
    assert args == ("GET", "/apps/mail/api/messages/100/attachment/1.2")


async def test_download_attachment_synthesizes_name_and_mime_without_headers(mocker):
    """Without Content-Disposition a synthetic name is used, and without a
    Content-Type the generic octet-stream, exactly as get_attachment reports."""
    mock_response = create_mock_response(content=b"data")
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mocker.patch.object(MailClient, "_make_request", return_value=mock_response)

    client = MailClient(mock_client, "testuser")
    content, mime, name = await client.download_attachment(100, "1.2")

    assert content == b"data"
    assert mime == "application/octet-stream"
    assert name == "attachment_100_1.2"


async def test_download_attachment_url_encodes_attachment_id(mocker):
    """A traversal-style attachment_id is percent-encoded in the URL path."""
    mock_response = create_mock_response(content=b"y")
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    client = MailClient(mock_client, "testuser")
    await client.download_attachment(100, "../../evil")

    args, _ = mock_make_request.call_args
    assert args == (
        "GET",
        "/apps/mail/api/messages/100/attachment/..%2F..%2Fevil",
    )


async def test_empty_data_returns_empty_list(mocker):
    """A non-list direct payload degrades to an empty list for list endpoints."""
    mock_response = create_mock_response(json_data={})
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mocker.patch.object(MailClient, "_make_request", return_value=mock_response)

    client = MailClient(mock_client, "testuser")
    assert await client.list_accounts() == []


async def test_ocs_meta_failure_raises_httpstatuserror(mocker):
    """HTTP 200 with an OCS meta failure code is re-raised as HTTPStatusError.

    The synthetic response carries the OCS statuscode so callers' 404/403
    handling applies (e.g. nc_mail_get_message maps 404 to 'not found').
    """
    mock_response = create_mock_response(
        status_code=200,
        json_data={
            "ocs": {
                "meta": {"status": "failure", "statuscode": 404, "message": "nope"},
                "data": None,
            }
        },
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mocker.patch.object(MailClient, "_make_request", return_value=mock_response)

    client = MailClient(mock_client, "testuser")
    with pytest.raises(httpx2.HTTPStatusError) as excinfo:
        await client.get_message(100)
    assert excinfo.value.response.status_code == 404


async def test_non_json_response_raises_requesterror(mocker):
    """A non-JSON 200 body on an OCS route (Mail app absent) raises RequestError."""
    mock_response = create_mock_response(
        status_code=200, content=b"<html>not found</html>"
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mocker.patch.object(MailClient, "_make_request", return_value=mock_response)

    client = MailClient(mock_client, "testuser")
    with pytest.raises(httpx2.RequestError):
        await client.get_message(100)


async def test_send_message_two_step_flow(mocker):
    """send_message stages via POST /outbox then sends via POST /outbox/{id}.

    Guards the create-response shape assumption (``data.id``) and the two-step
    flow that the integration suite can only xfail (the GreenMail outbox send
    fails before the success path).
    """
    create_response = create_mock_response(json_data={"data": {"id": 42}})
    send_response = create_mock_response(status_code=204, content=b"")
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", side_effect=[create_response, send_response]
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    result = await client.send_message(
        1, [{"email": "a@b.com", "label": "A"}], "Hi", "body"
    )

    assert result["success"] is True
    assert result["outbox_id"] == 42

    calls = mock_make_request.call_args_list
    assert calls[0].args == ("POST", "/apps/mail/api/outbox")
    assert calls[1].args == ("POST", "/apps/mail/api/outbox/42")


async def test_send_message_missing_outbox_id_raises(mocker):
    """A create response without ``data.id`` raises (so the server reports an error).

    Returning an error dict here would be discarded by the server tool, which
    would then report ``success=True`` on a covert failure.
    """
    create_response = create_mock_response(json_data={"unexpected": "shape"})
    mocker.patch.object(MailClient, "_make_request", return_value=create_response)

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.RequestError):
        await client.send_message(1, [{"email": "a@b.com", "label": "A"}], "Hi", "body")


# --- Write operations -------------------------------------------------------


async def test_set_flags_sends_flag_map_not_imap_names(mocker):
    """setFlags takes a {name: bool} map, not a list of ``\\Seen``-style names.

    The Mail app's ``MessagesController::setFlags`` iterates the map and runs
    each entry through ``FILTER_VALIDATE_BOOLEAN``; a list of IMAP flag names
    would be silently ignored, so the body shape is worth pinning.
    """
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(status_code=200, content=b""),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.set_flags(42, {"seen": True, "flagged": False})

    call = mock_make_request.call_args
    assert call.args == ("PUT", "/apps/mail/api/messages/42/flags")
    assert call.kwargs["json"] == {"flags": {"seen": True, "flagged": False}}


async def test_ensure_tag_reads_bare_tag_response(mocker):
    """POST /tags returns the bare Tag JSON, not a ``data``-wrapped envelope.

    The outbox routes wrap their payload in ``data``; the tag route does not
    (``TagsController::create`` returns ``new JSONResponse($tag)``), so reading
    ``data.id`` here would always come back empty.
    """
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(
            json_data={
                "id": 7,
                "displayName": "Vector Index",
                "imapLabel": "$vector_index",
                "color": "#0082c9",
            }
        ),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    tag = await client.ensure_tag("Vector Index")

    assert tag["id"] == 7
    assert tag["imapLabel"] == "$vector_index"
    call = mock_make_request.call_args
    assert call.args == ("POST", "/apps/mail/api/tags")
    assert call.kwargs["json"]["displayName"] == "Vector Index"


async def test_ensure_tag_without_id_raises(mocker):
    """An unexpected tag payload raises rather than yielding an id-less tag."""
    mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(json_data={"unexpected": "shape"}),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.RequestError):
        await client.ensure_tag("Vector Index")


async def test_set_and_remove_tag_url_encode_the_label(mocker):
    """IMAP labels start with ``$`` and may contain characters needing quoting."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(status_code=200, content=b""),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.set_tag(42, "$to do")
    await client.remove_tag(42, "$to do")

    calls = mock_make_request.call_args_list
    assert calls[0].args == ("PUT", "/apps/mail/api/messages/42/tags/%24to%20do")
    assert calls[1].args == ("DELETE", "/apps/mail/api/messages/42/tags/%24to%20do")


async def test_move_message_sends_dest_folder_id(mocker):
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(status_code=200, content=b""),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.move_message(42, 9)

    call = mock_make_request.call_args
    assert call.args == ("POST", "/apps/mail/api/messages/42/move")
    assert call.kwargs["json"] == {"destFolderId": 9}


async def test_delete_message_issues_delete(mocker):
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(status_code=200, content=b""),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.delete_message(42)

    assert mock_make_request.call_args.args == (
        "DELETE",
        "/apps/mail/api/messages/42",
    )


async def test_write_helpers_send_a_json_body(mocker):
    """Writes send JSON. Their CSRF exemption (``OCS-APIRequest``) is a client
    default, pinned in ``tests/unit/test_ocs_headers_are_shared``.
    """
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(status_code=200, content=b""),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.set_flags(42, {"seen": True})

    headers = mock_make_request.call_args.kwargs["headers"]
    assert headers["Content-Type"] == "application/json"


async def test_bodyless_writes_declare_no_json_content_type(mocker):
    """Tag remove / delete send no body, so they must not claim to send JSON."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(status_code=200, content=b""),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.delete_message(42)

    call = mock_make_request.call_args
    assert call.kwargs["json"] is None
    assert "Content-Type" not in call.kwargs["headers"]


async def test_send_message_outbox_payload(mocker):
    """Pin the outbox create body, which send_message shares with create_draft."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            create_mock_response(json_data={"data": {"id": 42}}),
            create_mock_response(status_code=204, content=b""),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.send_message(
        1,
        [{"email": "a@b.com", "label": "A"}],
        "Hi",
        "body",
        cc=[{"email": "c@d.com"}],
        references="<orig@example.com>",
    )

    assert mock_make_request.call_args_list[0].kwargs["json"] == {
        "accountId": 1,
        "subject": "Hi",
        "isHtml": False,
        "smimeSign": False,
        "smimeEncrypt": False,
        "to": [{"email": "a@b.com", "label": "A"}],
        "bodyPlain": "body",
        "cc": [{"email": "c@d.com"}],
        "inReplyToMessageId": "<orig@example.com>",
    }


def _outbox_created(outbox_id: int, kept: list[str]) -> httpx2.Response:
    """``OutboxController::create``'s answer: the LocalMessage with the
    attachments Mail kept (``LocalAttachment::jsonSerialize``)."""
    return create_mock_response(
        status_code=201,
        json_data={
            "status": "success",
            "data": {
                "id": outbox_id,
                "attachments": [
                    {"id": i, "type": "local", "fileName": name}
                    for i, name in enumerate(kept, 1)
                ],
            },
        },
    )


async def test_send_message_outbox_payload_with_attachments(mocker):
    """Attachments go out as Mail's ``cloud`` type, which Mail reads from Files."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            _outbox_created(42, ["invoice.pdf", "a.png"]),
            create_mock_response(status_code=204, content=b""),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.send_message(
        1,
        [{"email": "a@b.com"}],
        "Hi",
        "body",
        attachment_paths=["/Documents/invoice.pdf", "/Photos/a.png"],
    )
    assert mock_make_request.call_args_list[1].args == (
        "POST",
        "/apps/mail/api/outbox/42",
    )

    payload = mock_make_request.call_args_list[0].kwargs["json"]
    assert payload["attachments"] == [
        {"type": "cloud", "fileName": "/Documents/invoice.pdf"},
        {"type": "cloud", "fileName": "/Photos/a.png"},
    ]


async def test_outbox_payload_omits_attachments_when_none(mocker):
    payload = MailClient._local_message_payload(
        1, [], "s", "b", False, cc=None, bcc=None, attachment_paths=[]
    )
    assert "attachments" not in payload


# --- Drafts -----------------------------------------------------------------


def _staged_draft_response(draft_id: int = 42) -> httpx2.Response:
    """The 201 ``DraftsController::create`` answers with: a LocalMessage in ``data``."""
    return create_mock_response(
        status_code=201,
        json_data={
            "status": "success",
            "data": {"id": draft_id, "type": 1, "accountId": 1, "subject": "Hi"},
        },
    )


def _moved_response() -> httpx2.Response:
    """The 202 ``DraftsController::move`` answers with."""
    return create_mock_response(
        status_code=202,
        json_data={"status": "success", "data": "Message moved to IMAP"},
    )


async def test_create_draft_posts_a_local_message(mocker):
    """POST /drafts takes the same LocalMessage body as the outbox, minus the reply id.

    ``inReplyToMessageId`` is not sent: Mail does not carry it into the IMAP
    draft, so it would be dropped by the move anyway. ``isAiGenerated`` is
    always sent: every draft this client writes comes from an agent.
    """
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=_staged_draft_response()
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    draft = await client.create_draft(
        1,
        [{"email": "a@b.com", "label": "A"}],
        "Hi",
        "body",
        bcc=[{"email": "c@d.com"}],
    )

    assert draft["id"] == 42
    call = mock_make_request.call_args
    assert call.args == ("POST", "/apps/mail/api/drafts")
    assert call.kwargs["json"] == {
        "accountId": 1,
        "subject": "Hi",
        "isHtml": False,
        "smimeSign": False,
        "smimeEncrypt": False,
        "to": [{"email": "a@b.com", "label": "A"}],
        "bodyPlain": "body",
        "bcc": [{"email": "c@d.com"}],
        "isAiGenerated": True,
    }
    assert call.kwargs["headers"]["Content-Type"] == "application/json"


async def test_create_draft_sends_html_as_body_html(mocker):
    """An HTML body goes in ``bodyHtml``, and an empty recipient list is allowed."""
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=_staged_draft_response()
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.create_draft(1, [], "Hi", "<p>body</p>", is_html=True)

    body = mock_make_request.call_args.kwargs["json"]
    assert body["isHtml"] is True
    assert body["bodyHtml"] == "<p>body</p>"
    assert "bodyPlain" not in body
    assert body["to"] == []


async def test_save_draft_marks_the_draft_ai_generated(mocker):
    """The create step of save_draft carries ``isAiGenerated`` (Mail 5.12+)."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[_staged_draft_response(42), _moved_response()],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.save_draft(1, [], "Hi", "body")

    assert mock_make_request.call_args_list[0].kwargs["json"]["isAiGenerated"] is True


async def test_create_draft_without_id_raises(mocker):
    """A create response without ``data.id`` raises instead of moving nothing."""
    mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(
            status_code=201, json_data={"status": "success", "data": None}
        ),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.RequestError):
        await client.create_draft(1, [], "Hi", "body")


async def test_move_draft_to_imap_is_a_bodyless_post(mocker):
    """The move route takes no body, so it must not claim to send JSON."""
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=_moved_response()
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    result = await client.move_draft_to_imap(42)

    assert result["data"] == "Message moved to IMAP"
    call = mock_make_request.call_args
    assert call.args == ("POST", "/apps/mail/api/drafts/move/42")
    assert call.kwargs["json"] is None
    assert "Content-Type" not in call.kwargs["headers"]


async def test_delete_local_draft_issues_delete(mocker):
    """Only the staging record is addressed: ``/drafts/{id}``, never a message."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(
            status_code=202, json_data={"status": "success", "data": "Message deleted"}
        ),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.delete_local_draft(42)

    assert mock_make_request.call_args.args == ("DELETE", "/apps/mail/api/drafts/42")


async def test_save_draft_stages_then_moves_and_never_touches_the_outbox(mocker):
    """The draft flow is create + move; no outbox route may appear in it."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[_staged_draft_response(42), _moved_response()],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    result = await client.save_draft(1, [{"email": "a@b.com"}], "Hi", "body")

    assert result["draft"]["id"] == 42
    assert result["response"]["data"] == "Message moved to IMAP"
    paths = [call.args for call in mock_make_request.call_args_list]
    assert paths == [
        ("POST", "/apps/mail/api/drafts"),
        ("POST", "/apps/mail/api/drafts/move/42"),
    ]
    assert not any("/outbox" in path for _, path in paths)


async def test_save_draft_discards_the_staged_draft_when_the_move_fails(mocker):
    """A failed move must not leave an orphaned local draft behind.

    Mail keeps such a draft marked ``failed``; nothing lists local drafts and
    its background move skips failed ones, so it would never surface.
    """
    move_error = _http_error(500)
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            _staged_draft_response(42),
            move_error,
            create_mock_response(status_code=202, json_data={"status": "success"}),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        await client.save_draft(1, [], "Hi", "body")

    assert exc_info.value is move_error
    assert mock_make_request.call_args_list[-1].args == (
        "DELETE",
        "/apps/mail/api/drafts/42",
    )


async def test_save_draft_reports_the_move_error_when_cleanup_also_fails(
    mocker, caplog
):
    """The cleanup is best-effort: its failure is logged, the move error raised."""
    caplog.set_level(logging.WARNING, logger="nextcloud_client.mail")
    move_error = _http_error(500)
    mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            _staged_draft_response(42),
            move_error,
            _http_error(404),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        await client.save_draft(1, [], "Hi", "body")

    assert exc_info.value is move_error
    assert "Could not discard staged mail draft 42" in caplog.text


# --- Draft attachments ------------------------------------------------------


def _staged_with_attachments(*names: str, draft_id: int = 42) -> httpx2.Response:
    """A create answer whose LocalMessage carries ``names`` as stored attachments."""
    return create_mock_response(
        status_code=201,
        json_data={
            "status": "success",
            "data": {
                "id": draft_id,
                "accountId": 1,
                "subject": "Hi",
                "attachments": [
                    {"id": i, "type": "local", "fileName": name}
                    for i, name in enumerate(names, start=100)
                ],
            },
        },
    )


async def test_create_draft_sends_attachments_and_never_a_draft_id(mocker):
    """Attachments go in ``attachments``; ``draftId`` is never sent.

    ``draftId`` would make Mail flag that UID as deleted in the Drafts mailbox
    at create time, without checking the message is there.
    """
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=_staged_with_attachments("a.pdf")
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.create_draft(
        1,
        [],
        "Hi",
        "body",
        attachment_paths=["/Documents/a.pdf"],
        copied_attachments=[message_attachment(9, 501, "2", "offer.pdf")],
    )

    body = mock_make_request.call_args.kwargs["json"]
    assert body["attachments"] == [
        {
            "type": "message-attachment",
            "mailboxId": 9,
            "uid": 501,
            "id": "2",
            "fileName": "offer.pdf",
        },
        {"type": "cloud", "fileName": "/Documents/a.pdf"},
    ]
    assert "draftId" not in body


async def test_create_draft_without_attachments_sends_no_key(mocker):
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=_staged_draft_response()
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    await client.create_draft(
        1, [], "Hi", "body", attachment_paths=[], copied_attachments=[]
    )

    assert "attachments" not in mock_make_request.call_args.kwargs["json"]


@pytest.mark.parametrize(
    ("kept", "dropped"),
    [
        pytest.param(["offer.pdf", "unknown", "a.pdf"], None, id="all-kept"),
        pytest.param(["offer.pdf", "unknown"], ["/x/a.pdf"], id="file-dropped"),
        pytest.param(["unknown", "a.pdf"], ["offer.pdf"], id="copy-dropped"),
        pytest.param(["offer.pdf", "a.pdf"], ["unknown"], id="nameless-copy-dropped"),
    ],
)
async def test_save_draft_counts_copied_attachments_and_files(mocker, kept, dropped):
    """Both kinds count: a draft short of either is deleted, never moved."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[_staged_with_attachments(*kept), _moved_response()],
    )
    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")

    async def save():
        return await client.save_draft(
            1,
            [],
            "Hi",
            "body",
            attachment_paths=["/x/a.pdf"],
            copied_attachments=[
                message_attachment(9, 501, "2", "offer.pdf"),
                message_attachment(9, 501, "3", None),
            ],
        )

    if dropped is None:
        await save()
        last = ("POST", "/apps/mail/api/drafts/move/42")
    else:
        with pytest.raises(AttachmentsDroppedError) as exc_info:
            await save()
        assert exc_info.value.dropped == dropped
        last = ("DELETE", "/apps/mail/api/drafts/42")
    assert [call.args for call in mock_make_request.call_args_list] == [
        ("POST", "/apps/mail/api/drafts"),
        last,
    ]


async def test_get_message_body_reads_the_direct_route(mocker):
    """The body route carries the location the OCS message route leaves out."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        return_value=create_mock_response(
            json_data={"databaseId": 77, "accountId": 1, "mailboxId": 9, "uid": 5}
        ),
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    message = await client.get_message_body(77)

    assert message["mailboxId"] == 9
    assert mock_make_request.call_args.args == (
        "GET",
        "/apps/mail/api/messages/77/body",
    )


# ── Response parsing properties ─────────────────────────────────────────


def _raw(content: bytes, headers: dict | None = None) -> httpx2.Response:
    return httpx2.Response(
        200,
        content=content,
        headers=headers,
        request=httpx2.Request("GET", "https://nc.example.com/ocs"),
    )


_ocs_envelopes = st.fixed_dictionaries(
    {
        "ocs": st.fixed_dictionaries(
            {}, optional={"meta": json_values, "data": json_values}
        )
        | json_values
    }
)


@given(st.binary() | (json_values | _ocs_envelopes).map(json.dumps).map(str.encode))
@example(b"<html>not found</html>")
@example(b'{"ocs": {"meta": {"statuscode": Infinity}}}')
def test_ocs_body_raises_only_the_documented_errors(content):
    """Whatever a misbehaving server sends, callers see RequestError (not OCS)
    or HTTPStatusError (OCS said no), never a KeyError or TypeError."""
    try:
        _unwrap_ocs(_raw(content))
    except (httpx2.RequestError, httpx2.HTTPStatusError):
        pass


@st.composite
def ocs_outcomes(draw):
    """``(statuscode as sent, the HTTP status a failure is raised with or None)``.

    A missing or falsy statuscode is success; below 400 is success (mail's own
    rule, looser than the shared ``is_success``); 400 and above raise.
    """
    if draw(st.booleans()):
        return draw(st.sampled_from([None, 0, "", 100, 200])), None
    if draw(st.booleans()):
        return draw(st.integers(1, 399)), None
    code = draw(st.integers(400, 599))
    return draw(st.sampled_from([code, str(code)])), code


@given(ocs_outcomes(), comparable_json_values, st.text())
def test_ocs_envelope_yields_its_data_or_raises_its_code(outcome, data, message):
    statuscode, failure = outcome
    body = {"ocs": {"meta": {"statuscode": statuscode, "message": message}}}
    body["ocs"]["data"] = data
    response = _raw(json.dumps(body).encode())
    if failure is None:
        assert _unwrap_ocs(response) == data
        return
    with pytest.raises(httpx2.HTTPStatusError) as excinfo:
        _unwrap_ocs(response)
    assert excinfo.value.response.status_code == failure


#: Filenames that survive a quoted-string Content-Disposition unchanged.
_filenames = st.text(
    st.characters(min_codepoint=0x20, max_codepoint=0x7E, exclude_characters='"\\'),
    min_size=1,
    max_size=30,
).filter(lambda name: name.strip() == name)


#: ``[a-z]{1,10}/[a-z0-9.+-]{1,15}``, built from two texts rather than
#: ``st.from_regex``, which draws per character and so overran often enough
#: under Hypothesis's mutations to discard about a fifth of the examples.
_mimes = st.builds(
    "{}/{}".format,
    st.text(string.ascii_lowercase, min_size=1, max_size=10),
    st.text(string.ascii_lowercase + string.digits + ".+-", min_size=1, max_size=15),
)


@given(
    _filenames,
    _mimes,
    st.sampled_from(["", "; charset=binary", ";name=x"]),
    st.binary(max_size=64),
)
async def test_attachment_reads_its_bytes_mime_and_filename(
    filename, mime, params, content
):
    response = _raw(
        content,
        headers={
            "content-type": mime + params,
            "content-disposition": f'attachment; filename="{filename}"',
        },
    )
    async with nextcloud_httpx_client(
        base_url="https://nc.example.com",
        transport=httpx2.MockTransport(lambda request: response),
    ) as http:
        result = await MailClient(http, "testuser").download_attachment(7, "1.2")
    assert result == (content, mime, filename)


#: Dispositions that reach the filename decoding (quoted, RFC 2231 and its
#: continuations), with an arbitrary value; bare text almost never does.
_dispositions = st.tuples(
    st.sampled_from(
        [
            'attachment; filename="',
            "attachment; filename=",
            "attachment; filename*=",
            "inline; filename*=UTF-8''",
            "attachment; filename*0*=",
        ]
    ),
    st.text(),
).map("".join)


@given(st.none() | _dispositions | st.text())
@example("attachment; filename*=UTF-8''%E2%82%AC.txt")
@example("attachment; filename*=bogus''%ZZ")
def test_any_disposition_yields_a_filename_or_none(header):
    """Content-Disposition is server-controlled; a malformed one costs the real
    filename (the caller synthesises one), never the download."""
    name = MailClient._filename_from_disposition(header)
    assert name is None or isinstance(name, str)


async def test_get_message_location_reads_body_route(mocker):
    """The location lookup reads ``mailboxId``/``accountId`` from ``/body``."""
    mock_response = create_mock_response(
        json_data={"databaseId": 42, "accountId": 3, "mailboxId": 17, "body": "x"}
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)
    mock_make_request = mocker.patch.object(
        MailClient, "_make_request", return_value=mock_response
    )

    location = await MailClient(mock_client, "testuser").get_message_location(42)

    assert location == {"account_id": 3, "mailbox_id": 17}
    args, _ = mock_make_request.call_args
    assert args == ("GET", "/apps/mail/api/messages/42/body")


async def test_get_message_location_missing_keys_are_none(mocker):
    mocker.patch.object(
        MailClient, "_make_request", return_value=create_mock_response(json_data={})
    )
    mock_client = mocker.AsyncMock(spec=httpx2.AsyncClient)

    location = await MailClient(mock_client, "testuser").get_message_location(42)

    assert location == {"account_id": None, "mailbox_id": None}


# --- Attachments Mail dropped -------------------------------------------------


async def test_send_message_discards_the_outbox_message_when_mail_drops_a_file(
    mocker,
):
    """Mail kept one of two files (view-only share, storage failure...).

    The staged message is deleted and never sent, and the error names the
    file that was dropped.
    """
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            _outbox_created(42, ["invoice.pdf"]),
            create_mock_response(status_code=202, json_data={"status": "success"}),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(AttachmentsDroppedError) as exc_info:
        await client.send_message(
            1,
            [{"email": "a@b.com"}],
            "Hi",
            "body",
            attachment_paths=["/Documents/invoice.pdf", "/Shared/view-only.pdf"],
        )

    assert exc_info.value.dropped == ["/Shared/view-only.pdf"]
    calls = [c.args for c in mock_make_request.call_args_list]
    assert calls[1] == ("DELETE", "/apps/mail/api/outbox/42")
    assert ("POST", "/apps/mail/api/outbox/42") not in calls


async def test_save_draft_discards_the_staged_draft_when_mail_drops_a_file(mocker):
    """The draft is deleted before the move, so nothing reaches IMAP."""
    mock_make_request = mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[
            _staged_draft_response(42),
            create_mock_response(status_code=202, json_data={"status": "success"}),
        ],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(AttachmentsDroppedError) as exc_info:
        await client.save_draft(1, [], "Hi", "body", attachment_paths=["/a.pdf"])

    assert exc_info.value.kept == []
    calls = [c.args for c in mock_make_request.call_args_list]
    assert calls[1] == ("DELETE", "/apps/mail/api/drafts/42")
    assert ("POST", "/apps/mail/api/drafts/move/42") not in calls


async def test_a_failed_outbox_cleanup_is_logged_and_the_drop_still_raised(
    mocker, caplog
):
    caplog.set_level(logging.WARNING, logger="nextcloud_client.mail")
    mocker.patch.object(
        MailClient,
        "_make_request",
        side_effect=[_outbox_created(42, []), _http_error(500)],
    )

    client = MailClient(mocker.AsyncMock(spec=httpx2.AsyncClient), "testuser")
    with pytest.raises(AttachmentsDroppedError):
        await client.send_message(
            1, [{"email": "a@b.com"}], "Hi", "body", attachment_paths=["/a.pdf"]
        )

    assert "Could not discard staged outbox message 42" in caplog.text


def test_dropped_tells_same_named_files_apart_by_count():
    """Mail reports file names only, so two ``report.pdf`` count separately."""
    error = AttachmentsDroppedError(
        ["/A/report.pdf", "/B/report.pdf", "/c.png"], ["report.pdf", "c.png"]
    )

    assert error.dropped == ["/B/report.pdf"]
    assert "kept 2 of 3" in str(error)
