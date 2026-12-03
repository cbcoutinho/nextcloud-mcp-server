"""Client for Nextcloud file reminders (the ``files_reminders`` app).

A reminder is a per-user due date on a file. When it is due, Nextcloud sends
the user a notification about the file. The app ships with Nextcloud server
(since 27) and publishes no capability, so the only sign it is disabled is
its OCS routes answering 404 with OCS code 998
(:func:`.ocs.is_unknown_ocs_route`).

API: ``GET|PUT|DELETE /ocs/v2.php/apps/files_reminders/api/v1/{fileId}``,
see ``apps/files_reminders/lib/Controller/ApiController.php`` in the server.
"""

import logging
from datetime import datetime, timezone

from httpx2 import HTTPStatusError

from .base import BaseNextcloudClient
from .ocs import OCS_REQUEST_HEADERS, is_unknown_ocs_route, parse_ocs_envelope

logger = logging.getLogger(__name__)


class ReminderNotMovedError(RuntimeError):
    """Nextcloud answered "updated" (200) but kept the earlier due date.

    Observed on Nextcloud 34.0.5: a ``PUT`` for a file that already has a
    reminder returns 200, and a following ``GET`` still returns the old due
    date. Removing the reminder and setting it again does work there.
    """

    def __init__(self, file_id: int, requested: datetime, kept: str | None):
        self.file_id = file_id
        self.requested = requested
        self.kept = kept
        super().__init__(
            f"Nextcloud reported the reminder on file {file_id} as moved to "
            f"{requested.isoformat()}, but it still reads {kept}."
        )


def validate_reminder_due(due: datetime) -> datetime:
    """Check a reminder time as Nextcloud will, and return it in UTC.

    Raises ``ValueError`` for a naive time (Nextcloud would read it in the
    *server's* zone, not the caller's) and for one that is not in the future
    (Nextcloud refuses it with a bare 400 that names no reason).
    """
    if due.tzinfo is None or due.utcoffset() is None:
        raise ValueError(
            f"{due.isoformat()} has no timezone. Give an offset (e.g. +02:00) "
            "or Z for UTC."
        )
    # Whole seconds: Nextcloud stores the due date to the second, and a read
    # back must compare equal to what was sent.
    due_utc = due.astimezone(timezone.utc).replace(microsecond=0)
    if due_utc <= datetime.now(timezone.utc):
        raise ValueError(
            f"{due_utc.isoformat()} is not in the future. Nextcloud only "
            "accepts reminders that are still to come."
        )
    return due_utc


class FileRemindersClient(BaseNextcloudClient):
    """Client for the ``files_reminders`` OCS API."""

    app_name = "files_reminders"

    API_BASE = "/ocs/v2.php/apps/files_reminders/api/v1"

    # Own copy -- see the note in GroupsClient.
    _OCS_HEADERS: dict[str, str] = dict(OCS_REQUEST_HEADERS)

    async def get_reminder(self, file_id: int) -> str | None:
        """The reminder's due date as ISO 8601 (UTC), or None when none is set.

        Nextcloud answers ``{"dueDate": null}`` both when no reminder is set
        and when the file id does not resolve for the user.
        """
        response = await self._make_request(
            "GET", f"{self.API_BASE}/{int(file_id)}", headers=self._OCS_HEADERS
        )
        data = parse_ocs_envelope(response.json()).data
        due = data.get("dueDate") if isinstance(data, dict) else None
        return due if isinstance(due, str) and due else None

    async def set_reminder(self, file_id: int, due: datetime) -> bool:
        """Create or move the reminder on a file.

        Args:
            file_id: Nextcloud file id.
            due: When to remind. Must carry a timezone (Nextcloud would read a
                naive time in the *server's* zone) and lie in the future
                (Nextcloud refuses anything else with a bare 400).

        Returns:
            True when a reminder was created (201), False when an existing one
            was moved (200). A move is read back to confirm it, which costs
            one more request.

        Raises:
            ValueError: ``due`` is naive or not in the future
                (:func:`validate_reminder_due`). Checked here so the caller
                gets the reason, not the server's empty 400.
            ReminderNotMovedError: Nextcloud answered 200 but the reminder
                still reads its earlier due date.
            HTTPStatusError: 404 when the file does not exist for the user, or
                with OCS code 998 when ``files_reminders`` is disabled.
        """
        due_utc = validate_reminder_due(due)

        response = await self._make_request(
            "PUT",
            f"{self.API_BASE}/{int(file_id)}",
            json={"dueDate": due_utc.isoformat()},
            headers=self._OCS_HEADERS,
        )
        if response.status_code == 201:
            logger.info("Created reminder on file %s for %s", file_id, due_utc)
            return True

        # 200 "updated" is not trusted on its own: see ReminderNotMovedError.
        kept = await self.get_reminder(file_id)
        if kept is None or datetime.fromisoformat(kept) != due_utc:
            raise ReminderNotMovedError(file_id, due_utc, kept)
        logger.info("Moved reminder on file %s to %s", file_id, due_utc)
        return False

    async def remove_reminder(self, file_id: int) -> bool:
        """Remove the reminder on a file.

        Returns:
            True when a reminder was removed, False when there was none
            (HTTP 404 with OCS code 404, which is also what a file id that
            does not resolve gets). Either way no reminder remains.

        Raises:
            HTTPStatusError: 404 with OCS code 998 when ``files_reminders`` is
                disabled -- that 404 is not "nothing to remove", so it is not
                folded into False.
        """
        try:
            await self._make_request(
                "DELETE", f"{self.API_BASE}/{int(file_id)}", headers=self._OCS_HEADERS
            )
        except HTTPStatusError as e:
            if e.response.status_code == 404 and not is_unknown_ocs_route(e.response):
                logger.debug("No reminder to remove on file %s", file_id)
                return False
            raise
        logger.info("Removed reminder on file %s", file_id)
        return True
