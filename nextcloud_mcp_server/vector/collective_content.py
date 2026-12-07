"""The text a Collectives page is embedded from.

The processor (index time) and chunk-context expansion (query time) both build
a page's text here, so chunk offsets stored at index time line up with the text
context expansion slices.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from nextcloud_mcp_server.models.collectives import PageInfo, page_file_path

if TYPE_CHECKING:
    from nextcloud_client import NextcloudClient

#: Payload / DocumentTask metadata key holding the page's collective id. The
#: Collectives API addresses a page by (collective_id, page_id).
COLLECTIVE_ID_KEY = "collective_id"


def collective_page_text(title: str, body: str) -> str:
    """Title, then the page's markdown, as notes and Deck cards are built."""
    return f"{title}\n\n{body}" if body else title


async def fetch_collective_page(
    nc_client: NextcloudClient, collective_id: int, page_id: int
) -> tuple[PageInfo, str]:
    """Fetch a page's metadata and the text it is embedded from.

    Raises ``ValueError`` when Nextcloud does not report where the page's file
    is, and lets HTTP and decoding errors propagate to the caller.
    """
    page = PageInfo(**await nc_client.collectives.get_page(collective_id, page_id))
    path = page_file_path(page)
    if path is None:
        raise ValueError(
            f"Collectives page {page_id} in collective {collective_id} has no file path"
        )
    body, _, _ = await nc_client.webdav.read_file(path)
    return page, collective_page_text(page.title, body.decode("utf-8"))
