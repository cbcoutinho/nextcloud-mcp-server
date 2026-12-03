"""Client for the Nextcloud Collaborative File Locking app (``files_lock``).

Only release is wrapped. Reading a file's lock is a WebDAV ``PROPFIND``
(:meth:`WebDAVClient.get_lock`), and locking a file is something editors and
sync clients do for themselves.

``files_lock`` is not shipped with Nextcloud server; it comes from the app
store (and with Nextcloud Office / Hub bundles). Without it the OCS route does
not exist and Nextcloud answers 404 with OCS code 998
(:func:`.ocs.is_unknown_ocs_route`).

See https://github.com/nextcloud/files_lock#ocs-api.
"""

import logging

from httpx2 import HTTPStatusError

from .base import BaseNextcloudClient
from .ocs import OCS_REQUEST_HEADERS

logger = logging.getLogger(__name__)


class FilesLockClient(BaseNextcloudClient):
    """Client for the ``files_lock`` OCS API."""

    app_name = "files_lock"

    API_BASE = "/ocs/v2.php/apps/files_lock/lock"

    # Own copy -- see the note in GroupsClient.
    _OCS_HEADERS: dict[str, str] = dict(OCS_REQUEST_HEADERS)

    async def unlock(self, file_id: int) -> bool:
        """Release the lock on a file.

        Uses ``DELETE /ocs/v2.php/apps/files_lock/lock/{fileId}``. The app
        checks the request as a user-type unlock by the current user, so it
        succeeds when the caller holds the lock, or when the lock is a user or
        app lock on a file in the caller's own storage (files_lock 34.0.1
        ``LockService::canUnlock``; group folders and external storage do not
        count as owned). The second case is what releases an app lock left
        behind by a collaborative editor (Text, Office). A token lock needs
        the user who holds it.

        Args:
            file_id: Nextcloud file id (see :meth:`WebDAVClient.get_fileid`).

        Returns:
            True when a lock was released, False when the file was not locked
            (HTTP 412). A 412 is an answer, not a failure: the end state the
            caller asked for already holds.

        Raises:
            HTTPStatusError: 423 when files_lock refuses the caller (see
                above). ``_make_request`` treats 423 as
                transient and retries it a few times (a few seconds in all)
                before re-raising, so a refusal arrives with that delay. 404
                with OCS code 998 when ``files_lock`` is not installed.
        """
        try:
            await self._make_request(
                "DELETE", f"{self.API_BASE}/{int(file_id)}", headers=self._OCS_HEADERS
            )
        except HTTPStatusError as e:
            if e.response.status_code == 412:
                logger.debug("File %s was not locked", file_id)
                return False
            raise
        logger.info("Released lock on file %s", file_id)
        return True
