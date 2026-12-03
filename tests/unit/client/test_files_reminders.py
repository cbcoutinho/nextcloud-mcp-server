"""The files_reminders OCS client.

Shapes from ``apps/files_reminders/lib/Controller/ApiController.php``: GET
answers ``{"dueDate": iso | null}``, PUT answers 201 created / 200 moved / 400
for a time that is not in the future, DELETE answers 404 when no reminder is
set. A disabled app answers every route 404 with OCS code 998, which must not
be mistaken for "no reminder".
"""

from datetime import datetime, timedelta, timezone

import httpx2
import pytest
from httpx2 import AsyncClient, HTTPStatusError
from nextcloud_client.files_reminders import (
    FileRemindersClient,
    ReminderNotMovedError,
    validate_reminder_due,
)

pytestmark = pytest.mark.unit


def _ocs(status: int, data: object = None, code: int | None = None) -> httpx2.Response:
    request = httpx2.Request(
        "GET", "https://nc.example/ocs/v2.php/apps/files_reminders"
    )
    body = {
        "ocs": {"meta": {"statuscode": code or status, "message": ""}, "data": data}
    }
    return httpx2.Response(status, json=body, request=request)


def _client(mocker, *responses: httpx2.Response):
    http = mocker.AsyncMock(spec=AsyncClient)
    http.request.side_effect = list(responses)
    return FileRemindersClient(http, "alice"), http


def _in(hours: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=hours)


class TestGetReminder:
    async def test_returns_the_due_date(self, mocker):
        client, http = _client(
            mocker, _ocs(200, {"dueDate": "2030-01-02T09:00:00+00:00"})
        )

        assert await client.get_reminder(42) == "2030-01-02T09:00:00+00:00"
        method, url = http.request.call_args.args
        assert (method, url) == ("GET", "/ocs/v2.php/apps/files_reminders/api/v1/42")

    async def test_no_reminder_is_none(self, mocker):
        client, _ = _client(mocker, _ocs(200, {"dueDate": None}))

        assert await client.get_reminder(42) is None

    async def test_disabled_app_raises(self, mocker):
        client, _ = _client(mocker, _ocs(404, [], code=998))

        with pytest.raises(HTTPStatusError):
            await client.get_reminder(42)


class TestSetReminder:
    async def test_created_sends_utc_iso(self, mocker):
        client, http = _client(mocker, _ocs(201, []))
        due = _in(24).astimezone(timezone(timedelta(hours=2))).replace(microsecond=0)

        assert await client.set_reminder(42, due) is True

        method, url = http.request.call_args.args
        assert (method, url) == ("PUT", "/ocs/v2.php/apps/files_reminders/api/v1/42")
        sent = http.request.call_args.kwargs["json"]["dueDate"]
        assert sent.endswith("+00:00")
        assert datetime.fromisoformat(sent) == due

    async def test_moved_is_read_back_and_returns_false(self, mocker):
        due = _in(1).replace(microsecond=0)
        client, http = _client(
            mocker, _ocs(200, []), _ocs(200, {"dueDate": due.isoformat()})
        )

        assert await client.set_reminder(42, due) is False
        assert [c.args[0] for c in http.request.call_args_list] == ["PUT", "GET"]

    async def test_move_the_server_did_not_make_raises(self, mocker):
        """Nextcloud 34.0.5 answers 200 to a move and keeps the old due date."""
        kept = "2030-01-02T09:00:00+00:00"
        client, _ = _client(mocker, _ocs(200, []), _ocs(200, {"dueDate": kept}))

        with pytest.raises(ReminderNotMovedError) as exc:
            await client.set_reminder(42, _in(1))

        assert exc.value.kept == kept
        assert exc.value.file_id == 42

    async def test_sub_second_precision_is_dropped_before_sending(self, mocker):
        """Nextcloud stores whole seconds, so a read back must match those."""
        due = _in(1).replace(microsecond=654321)
        whole = due.replace(microsecond=0)
        client, http = _client(
            mocker, _ocs(200, []), _ocs(200, {"dueDate": whole.isoformat()})
        )

        assert await client.set_reminder(42, due) is False
        sent = http.request.call_args_list[0].kwargs["json"]["dueDate"]
        assert datetime.fromisoformat(sent) == whole

    async def test_naive_time_is_refused_before_sending(self, mocker):
        client, http = _client(mocker)

        with pytest.raises(ValueError, match="no timezone"):
            await client.set_reminder(42, datetime(2030, 1, 2, 9, 0))

        http.request.assert_not_awaited()

    async def test_past_time_is_refused_before_sending(self, mocker):
        client, http = _client(mocker)

        with pytest.raises(ValueError, match="not in the future"):
            await client.set_reminder(42, _in(-1))

        http.request.assert_not_awaited()

    async def test_server_400_propagates(self, mocker):
        """Clock skew can still let the server refuse a time we accepted."""
        client, _ = _client(mocker, _ocs(400, []))

        with pytest.raises(HTTPStatusError) as exc:
            await client.set_reminder(42, _in(1))

        assert exc.value.response.status_code == 400

    async def test_missing_file_propagates_404(self, mocker):
        client, _ = _client(mocker, _ocs(404, []))

        with pytest.raises(HTTPStatusError) as exc:
            await client.set_reminder(42, _in(1))

        assert exc.value.response.status_code == 404


class TestRemoveReminder:
    async def test_removed(self, mocker):
        client, http = _client(mocker, _ocs(200, []))

        assert await client.remove_reminder(42) is True
        assert http.request.call_args.args[0] == "DELETE"

    async def test_nothing_to_remove_is_false(self, mocker):
        client, _ = _client(mocker, _ocs(404, []))

        assert await client.remove_reminder(42) is False

    async def test_disabled_app_is_not_nothing_to_remove(self, mocker):
        client, _ = _client(mocker, _ocs(404, [], code=998))

        with pytest.raises(HTTPStatusError):
            await client.remove_reminder(42)


class TestValidateReminderDue:
    def test_returns_utc(self):
        due = _in(2).astimezone(timezone(timedelta(hours=-5)))
        assert validate_reminder_due(due).utcoffset() == timedelta(0)

    @pytest.mark.parametrize(
        "due, reason",
        [
            (datetime(2030, 1, 2, 9, 0), "no timezone"),
            (datetime(2000, 1, 2, 9, 0, tzinfo=timezone.utc), "not in the future"),
        ],
        ids=["naive", "past"],
    )
    def test_refuses(self, due, reason):
        with pytest.raises(ValueError, match=reason):
            validate_reminder_due(due)
