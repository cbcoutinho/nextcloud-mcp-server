"""A fake Collectives API for the tag-policy tests (GHSA-595j-6r48-4344).

``install_collectives`` patches ``tag_exclusion._collectives_client`` so the
policy builders, which build their Collectives client from the WebDAV client,
talk to an ``AsyncMock`` instead. Every collective, page and tag name here is
invented.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2

TE = "nextcloud_mcp_server.server.tag_exclusion"

COLLECTIVE_ID = 3
COLLECTIVE_PATH = ".Collectives/Team Handbook"
NO_AI_TAG = 7
AI_OK_TAG = 8
TAGS = [
    {"id": NO_AI_TAG, "collectiveId": COLLECTIVE_ID, "name": "no-ai", "color": ""},
    {"id": AI_OK_TAG, "collectiveId": COLLECTIVE_ID, "name": "ai-ok", "color": ""},
]

#: The paths of the pages :func:`page` builds below.
ONBOARDING = f"{COLLECTIVE_PATH}/Onboarding.md"
HOLIDAY_PLAN = f"{COLLECTIVE_PATH}/Holiday Plan.md"
PROJECTS_DIR = f"{COLLECTIVE_PATH}/Projects"
PROJECTS_README = f"{PROJECTS_DIR}/Readme.md"
ROADMAP = f"{PROJECTS_DIR}/Roadmap.md"


def page(
    page_id: int,
    title: str,
    tags: list[int],
    *,
    file_name: str | None = None,
    file_path: str = "",
    collective_path: str = COLLECTIVE_PATH,
) -> dict:
    """A raw page record as the Collectives API returns it."""
    return {
        "id": page_id,
        "title": title,
        "emoji": None,
        "fileName": file_name or f"{title}.md",
        "filePath": file_path,
        "collectivePath": collective_path,
        "parentId": 0,
        "timestamp": 1924990000,
        "size": 10,
        "tags": tags,
    }


def onboarding(tags: list[int]) -> dict:
    """The leaf page ``Onboarding.md``."""
    return page(11, "Onboarding", tags)


def holiday_plan(tags: list[int]) -> dict:
    """The leaf page ``Holiday Plan.md``."""
    return page(12, "Holiday Plan", tags)


def projects(tags: list[int]) -> dict:
    """The page ``Projects``, which has subpages: ``Projects/Readme.md``."""
    return page(13, "Projects", tags, file_name="Readme.md", file_path="Projects")


def not_found() -> httpx2.HTTPStatusError:
    """The error a server without the Collectives app answers with."""
    request = httpx2.Request("GET", "http://nextcloud.invalid/ocs")
    return httpx2.HTTPStatusError(
        "404", request=request, response=httpx2.Response(404, request=request)
    )


def install_collectives(
    mocker, pages: list[dict], *, collectives: list[dict] | None = None
) -> AsyncMock:
    """Serve one collective with *pages*; return the fake Collectives client."""
    fake = AsyncMock()
    fake.get_collectives.return_value = (
        [{"id": COLLECTIVE_ID, "name": "Team Handbook"}]
        if collectives is None
        else collectives
    )
    fake.get_pages.return_value = pages
    fake.get_tags.return_value = TAGS
    mocker.patch(f"{TE}._collectives_client", return_value=fake)
    return fake


def set_tag_settings(mocker, *, excluded: str = "", allowed: str = "") -> None:
    """Set ``EXCLUDED_TAGS`` / ``ALLOWED_TAGS`` for the policy builders."""
    mocker.patch(
        f"{TE}.get_settings",
        return_value=SimpleNamespace(excluded_tags=excluded, allowed_tags=allowed),
    )


def no_system_tags() -> AsyncMock:
    """A WebDAV client on which no system tag exists."""
    webdav = AsyncMock()
    webdav.get_tag_by_name = AsyncMock(return_value=None)
    return webdav
