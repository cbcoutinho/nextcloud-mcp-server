"""nc_mail_list_messages fetches a mailbox's changes before reading it.

Mail serves listings from its cache, which its background job fills only every
15 minutes to 6 hours, and only for INBOX and the mailboxes set to sync in the
background. The tool therefore asks Mail to sync the mailbox first, as the web
UI does when a mailbox is opened, within a time budget, and says in
``sync_status``/``notice`` when the answer had to come from the cache.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from nextcloud_client.mail import MailboxNotCachedError

from nextcloud_mcp_server.server.mail import (
    FORCE_SYNC_TIMEOUT_SECONDS,
    SYNC_TIMEOUT_SECONDS,
    configure_mail_tools,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def basicauth_mode():
    with patch(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        return_value=SimpleNamespace(enable_login_flow=False),
    ):
        yield


@pytest.fixture
def list_messages():
    mcp = MCPServer(name="test-mail-list-sync")
    configure_mail_tools(mcp)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    return tools["nc_mail_list_messages"].fn


@pytest.fixture
def mail(mocker):
    mail = AsyncMock()
    client = SimpleNamespace(mail=mail)

    async def fake_get_client(ctx):
        return client

    mocker.patch(
        "nextcloud_mcp_server.server.mail.get_client", side_effect=fake_get_client
    )
    return mail


def _ctx() -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace())


def _page(*ids: int) -> list[dict]:
    return [{"databaseId": i, "subject": f"m{i}"} for i in ids]


def _ids(response) -> list[int]:
    return [m.database_id for m in response.results]


async def test_syncs_the_page_and_reads_it_again(list_messages, mail):
    """The cached page names the known messages; after the sync the page is
    read again, with the new message and without the vanished one."""
    mail.list_messages.side_effect = [_page(2, 1), _page(3, 2)]
    mail.sync_mailbox_changes.return_value = "synced"

    response = await list_messages(16, _ctx())

    assert _ids(response) == [3, 2]
    assert response.sync_status == "synced"
    assert response.notice is None
    mail.sync_mailbox_changes.assert_awaited_once_with(
        16, [2, 1], deadline=SYNC_TIMEOUT_SECONDS
    )
    for call in mail.list_messages.await_args_list:
        assert call.kwargs["sync_if_uncached"] is False


@pytest.mark.parametrize("result", ["timed_out", "not_cached"])
async def test_a_slow_sync_answers_from_the_cache(list_messages, mail, result):
    mail.list_messages.return_value = _page(2, 1)
    mail.sync_mailbox_changes.return_value = result

    response = await list_messages(16, _ctx())

    assert _ids(response) == [2, 1]
    assert response.sync_status == "timed_out"
    assert "force_sync=true" in response.notice
    assert mail.list_messages.await_count == 1


async def test_a_running_sync_answers_from_the_cache(list_messages, mail):
    mail.list_messages.return_value = _page(1)
    mail.sync_mailbox_changes.return_value = "busy"

    response = await list_messages(16, _ctx())

    assert _ids(response) == [1]
    assert response.sync_status == "busy"
    assert "Another sync" in response.notice


async def test_force_sync_waits_longer(list_messages, mail):
    mail.list_messages.side_effect = [_page(1), _page(1)]
    mail.sync_mailbox_changes.return_value = "synced"

    await list_messages(16, _ctx(), sync=False, force_sync=True)

    assert mail.sync_mailbox_changes.await_args.kwargs["deadline"] == (
        FORCE_SYNC_TIMEOUT_SECONDS
    )


async def test_force_sync_timeout_does_not_suggest_itself(list_messages, mail):
    mail.list_messages.return_value = _page(1)
    mail.sync_mailbox_changes.return_value = "timed_out"

    response = await list_messages(16, _ctx(), force_sync=True)

    assert "force_sync=true" not in response.notice


@pytest.mark.parametrize(
    "kwargs", [{"cursor": 5}, {"sync": False}], ids=["later-page", "sync-off"]
)
async def test_no_sync_for_later_pages_or_when_turned_off(list_messages, mail, kwargs):
    """Later pages read the cache the first page synced, so paging stays
    consistent; sync=False reads the cache only."""
    mail.list_messages.return_value = _page(1)

    response = await list_messages(16, _ctx(), **kwargs)

    assert response.sync_status == "skipped"
    mail.sync_mailbox_changes.assert_not_awaited()
    assert mail.list_messages.await_args.kwargs["sync_if_uncached"] is True


async def test_an_uncached_mailbox_is_loaded_within_the_budget(list_messages, mail):
    mail.list_messages.side_effect = [MailboxNotCachedError(16), _page(4)]
    mail.sync_mailbox.return_value = True

    response = await list_messages(16, _ctx())

    assert _ids(response) == [4]
    assert response.sync_status == "initial_sync"
    mail.sync_mailbox.assert_awaited_once_with(16, deadline=SYNC_TIMEOUT_SECONDS)
    mail.sync_mailbox_changes.assert_not_awaited()


async def test_an_unfinished_first_load_is_an_error_not_an_empty_list(
    list_messages, mail
):
    """Nothing cached and the first load not done: an empty result would read
    as an empty mailbox, so the call fails and names force_sync."""
    mail.list_messages.side_effect = MailboxNotCachedError(16)
    mail.sync_mailbox.return_value = False

    with pytest.raises(MCPError, match="not an empty mailbox") as exc_info:
        await list_messages(16, _ctx())

    assert "force_sync=true" in str(exc_info.value)


async def test_force_sync_gives_the_first_load_more_time(list_messages, mail):
    mail.list_messages.side_effect = MailboxNotCachedError(16)
    mail.sync_mailbox.return_value = False

    with pytest.raises(MCPError) as exc_info:
        await list_messages(16, _ctx(), force_sync=True)

    mail.sync_mailbox.assert_awaited_once_with(16, deadline=FORCE_SYNC_TIMEOUT_SECONDS)
    assert "force_sync=true" not in str(exc_info.value)


@pytest.mark.parametrize(
    "error",
    [
        httpx2.HTTPStatusError(
            "boom",
            request=httpx2.Request("POST", "http://nc/sync"),
            response=httpx2.Response(500),
        ),
        httpx2.RemoteProtocolError("connection dropped"),
    ],
    ids=["http-500", "transport"],
)
async def test_a_failed_sync_answers_from_the_cache(list_messages, mail, error):
    """IMAP unreachable or Mail failing: the cached page is still an answer,
    as it was before the tool synced at all."""
    mail.list_messages.return_value = _page(2, 1)
    mail.sync_mailbox_changes.side_effect = error

    response = await list_messages(16, _ctx())

    assert _ids(response) == [2, 1]
    assert response.sync_status == "failed"
    assert "cache" in response.notice
    assert mail.list_messages.await_count == 1


async def test_force_sync_on_a_later_page_says_it_was_not_applied(list_messages, mail):
    mail.list_messages.return_value = _page(1)

    response = await list_messages(16, _ctx(), cursor=5, force_sync=True)

    assert response.sync_status == "skipped"
    assert "first page only" in response.notice
    mail.sync_mailbox_changes.assert_not_awaited()


def _locked() -> httpx2.HTTPStatusError:
    """Mail's MailboxLockedException: another sync holds the mailbox."""
    return httpx2.HTTPStatusError(
        "locked",
        request=httpx2.Request("GET", "http://nc/messages"),
        response=httpx2.Response(409),
    )


@pytest.mark.parametrize(
    ("force_sync", "budget"),
    [(False, SYNC_TIMEOUT_SECONDS), (True, FORCE_SYNC_TIMEOUT_SECONDS)],
)
async def test_the_first_read_waits_for_a_lock_within_the_budget(
    list_messages, mail, force_sync, budget
):
    mail.list_messages.side_effect = _locked()

    with pytest.raises(MCPError, match="Another sync of mailbox 16") as exc_info:
        await list_messages(16, _ctx(), force_sync=force_sync)

    assert mail.list_messages.await_args.kwargs["lock_wait"] == budget
    assert ("force_sync=true" in str(exc_info.value)) is not force_sync


async def test_a_lock_after_the_sync_answers_with_the_page_already_read(
    list_messages, mail
):
    """Another sync took the mailbox between ours and the second read."""
    mail.list_messages.side_effect = [_page(2, 1), _locked()]
    mail.sync_mailbox_changes.return_value = "synced"

    response = await list_messages(16, _ctx())

    assert _ids(response) == [2, 1]
    assert response.sync_status == "busy"
    assert mail.list_messages.await_args.kwargs["lock_wait"] == 0


async def test_another_error_after_the_sync_is_still_an_error(list_messages, mail):
    forbidden = httpx2.HTTPStatusError(
        "forbidden",
        request=httpx2.Request("GET", "http://nc/messages"),
        response=httpx2.Response(403),
    )
    mail.list_messages.side_effect = [_page(1), forbidden]
    mail.sync_mailbox_changes.return_value = "synced"

    with pytest.raises(MCPError, match="403"):
        await list_messages(16, _ctx())
