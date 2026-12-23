"""Nextcloud Groups API client."""

import logging
from typing import List

from .base import BaseNextcloudClient
from .ocs import OCS_REQUEST_HEADERS

logger = logging.getLogger(__name__)


class GroupsClient(BaseNextcloudClient):
    """Client for Nextcloud Groups API operations.

    Requests go through :meth:`BaseNextcloudClient._make_request`, matching
    every other app client: that is what feeds the tracing spans and the
    ``mcp_nextcloud_api_requests_total`` metric, and it raises for status on
    the caller's behalf. ``_make_request`` is already decorated with
    ``@retry_on_429``, which is why these methods carry no copy of their own.
    An outer copy would not be harmless:

    * for **429** it is dead weight -- the inner loop reports exhaustion as
      ``RuntimeError``, which ``retry_on_429`` does not catch, so the budget
      stays at ``MAX_RETRIES`` attempts;
    * for **423** it would multiply the budget -- the inner loop re-raises the
      original 423 ``HTTPStatusError`` once its lock retries run out, the outer
      copy catches that and starts its own lock retries, so a persistently
      locked call would cost ``(LOCK_MAX_RETRIES + 1) ** 2`` attempts instead
      of ``LOCK_MAX_RETRIES + 1``.
    """

    app_name = "groups"

    # Own copy: the module-level dict is shared by every OCS client, so passing
    # it straight through would make any future in-place edit a cross-client bug.
    #
    # It is still ONE object per class, not per instance or per call. Nothing
    # mutates it today, and httpx2 does not touch the dict it is handed. But a
    # future `additional_headers` parameter reaching for
    # `self._OCS_HEADERS.update(...)` would leak into every instance and every
    # later call -- build `{**self._OCS_HEADERS, ...}` instead.
    _OCS_HEADERS: dict[str, str] = dict(OCS_REQUEST_HEADERS)

    async def search_groups(
        self,
        search: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> List[str]:
        """
        Search for groups on the Nextcloud server.

        Args:
            search: Optional search string to filter groups
            limit: Optional limit for number of results
            offset: Optional offset for pagination

        Returns:
            List of group IDs matching the search criteria
        """
        params = {}
        if search is not None:
            params["search"] = search
        if limit is not None:
            params["limit"] = limit
        if offset is not None:
            params["offset"] = offset

        response = await self._make_request(
            "GET",
            "/ocs/v2.php/cloud/groups",
            params=params,
            headers=self._OCS_HEADERS,
        )
        data = response.json()

        groups = data["ocs"]["data"].get("groups", [])
        return groups

    async def create_group(self, groupid: str) -> None:
        """
        Create a new group.

        Args:
            groupid: The group ID to create

        Raises:
            HTTPStatusError: If the request fails (e.g., group already exists)
        """
        await self._make_request(
            "POST",
            "/ocs/v2.php/cloud/groups",
            data={"groupid": groupid},
            headers=self._OCS_HEADERS,
        )
        logger.info("Created group: %s", groupid)

    async def delete_group(self, groupid: str) -> None:
        """
        Delete a group.

        Args:
            groupid: The group ID to delete

        Raises:
            HTTPStatusError: If the request fails (e.g., group doesn't exist)
        """
        await self._make_request(
            "DELETE",
            f"/ocs/v2.php/cloud/groups/{groupid}",
            headers=self._OCS_HEADERS,
        )
        logger.info("Deleted group: %s", groupid)

    async def get_group_members(self, groupid: str) -> List[str]:
        """
        Get members of a group.

        Args:
            groupid: The group ID

        Returns:
            List of usernames in the group
        """
        response = await self._make_request(
            "GET",
            f"/ocs/v2.php/cloud/groups/{groupid}",
            headers=self._OCS_HEADERS,
        )
        data = response.json()

        users = data["ocs"]["data"].get("users", [])
        return users

    async def get_group_subadmins(self, groupid: str) -> List[str]:
        """
        Get subadmins of a group.

        Args:
            groupid: The group ID

        Returns:
            List of usernames who are subadmins of the group
        """
        response = await self._make_request(
            "GET",
            f"/ocs/v2.php/cloud/groups/{groupid}/subadmins",
            headers=self._OCS_HEADERS,
        )
        data = response.json()

        # The API returns data as a list or dict depending on results
        subadmins_data = data["ocs"]["data"]
        if isinstance(subadmins_data, list):
            return subadmins_data
        return []

    async def update_group_displayname(self, groupid: str, displayname: str) -> None:
        """
        Update a group's display name.

        Args:
            groupid: The group ID
            displayname: The new display name

        Raises:
            HTTPStatusError: If the request fails
        """
        await self._make_request(
            "PUT",
            f"/ocs/v2.php/cloud/groups/{groupid}",
            data={"key": "displayname", "value": displayname},
            headers=self._OCS_HEADERS,
        )
        logger.info("Updated group %s displayname to: %s", groupid, displayname)
