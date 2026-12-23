"""The text a Collectives page is embedded from.

The processor (index time) and chunk-context expansion (query time) both build
a page's text here, so chunk offsets stored at index time line up with the text
context expansion slices.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from nextcloud_mcp_server.models.collectives import (
    CollectiveTagNames,
    CollectiveTagsUnavailable,
    PageInfo,
    page_file_path,
)

if TYPE_CHECKING:
    from nextcloud_client import NextcloudClient

    from nextcloud_mcp_server.server.tag_exclusion import FileAccessPolicy


class _HasWebDAV(Protocol):
    """A Nextcloud client, or the search layer's protocol for one."""

    @property
    def webdav(self) -> Any: ...


#: Payload / DocumentTask metadata key holding the page's collective id. The
#: Collectives API addresses a page by (collective_id, page_id).
COLLECTIVE_ID_KEY = "collective_id"


def collective_page_text(title: str, body: str) -> str:
    """Title, then the page's markdown, as notes and Deck cards are built."""
    return f"{title}\n\n{body}" if body else title


class CollectivePageDenied(Exception):
    """``EXCLUDED_TAGS`` / ``ALLOWED_TAGS`` deny the page.

    The policy is server-wide, so the caller removes the page's shared points
    for every reader.
    """


class CollectivePagePolicyUnavailable(Exception):
    """The tag policy could not be resolved: read nothing, evict nothing."""


async def collective_page_policy(client: _HasWebDAV) -> FileAccessPolicy | None:
    """The tag policy for Collectives page files, failing closed.

    ``None`` when neither ``EXCLUDED_TAGS`` nor ``ALLOWED_TAGS`` is set: then
    no request is made and ``client.webdav`` is not touched.

    Raises:
        CollectivePagePolicyUnavailable: If building the policy raised, or the
            ``ALLOWED_TAGS`` lookup failed (``deny_all``).
    """
    # Lazy import: server.tag_exclusion pulls the server package, which the
    # search layer must not load at module import (same cycle as verification).
    from nextcloud_mcp_server.server.tag_exclusion import (  # noqa: PLC0415
        configured_page_access_policy,
        tag_policy_configured,
    )

    if not tag_policy_configured():
        return None
    try:
        # The page's own Collectives tags are checked by the caller, so the
        # policy skips listing every collective's pages for them.
        policy = await configured_page_access_policy(client.webdav)
    except Exception as e:
        raise CollectivePagePolicyUnavailable("tag policy lookup failed") from e
    if policy is not None and policy.deny_all:
        raise CollectivePagePolicyUnavailable("ALLOWED_TAGS lookup failed")
    return policy


async def fetch_collective_page(
    nc_client: NextcloudClient, collective_id: int, page_id: int
) -> tuple[PageInfo, str]:
    """Fetch a page's metadata and the text it is embedded from.

    The page passes the ``EXCLUDED_TAGS`` / ``ALLOWED_TAGS`` check (system
    tags on its file and folders, and its Collectives tags) before its file
    is read, so neither indexing nor chunk-context expansion sees a
    denied page's text.

    Raises:
        ValueError: If Nextcloud does not report where the page's file is.
        CollectivePageDenied: If the tag policy denies the page's file.
        CollectivePagePolicyUnavailable: If the tag policy, or the
            collective's tag list, cannot be resolved.

    HTTP and decoding errors propagate to the caller.
    """
    page = PageInfo(**await nc_client.collectives.get_page(collective_id, page_id))
    path = page_file_path(page)
    if path is None:
        raise ValueError(
            f"Collectives page {page_id} in collective {collective_id} has no file path"
        )
    policy = await collective_page_policy(nc_client)
    if policy is None:
        tag_names: list[str] = []
    else:
        try:
            tag_names = await CollectiveTagNames(nc_client).names(
                collective_id, page.tags
            )
        except CollectiveTagsUnavailable as e:
            raise CollectivePagePolicyUnavailable(str(e)) from e
    if policy is not None and not policy.permits_page(path, tag_names):
        raise CollectivePageDenied(
            f"Collectives page {page_id} in collective {collective_id} is denied "
            "by EXCLUDED_TAGS / ALLOWED_TAGS"
        )
    body, _, _ = await nc_client.webdav.read_file(path)
    return page, collective_page_text(page.title, body.decode("utf-8"))
