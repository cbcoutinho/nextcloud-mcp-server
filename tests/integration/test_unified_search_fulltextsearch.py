"""End-to-end tests for ``nc_search`` through Nextcloud Full Text Search.

Needs the ``fulltextsearch`` compose profile: Elasticsearch, plus the
fulltextsearch, files_fulltextsearch and fulltextsearch_elasticsearch apps set
up by ``app-hooks/post-installation/15-setup-fulltextsearch.sh``::

    docker compose --profile fulltextsearch --profile single-user up --build -d

The uploaded file's *name* does not contain the search term, only its body,
so a hit proves content search; the core ``files`` provider (names only) must
not find it. The test indexes with ``occ fulltextsearch:index`` rather than
waiting for the cron job.

Upstream Nextcloud is not a Pact participant (ADR-029): this lane is the
contract for the fulltextsearch provider's entries.
"""

import json
import logging
import uuid

import anyio
import pytest
from mcp import ClientSession
from nextcloud_client import NextcloudClient

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)


def _json(result) -> dict:
    assert not result.is_error, result.content
    content = result.content[0]
    return json.loads(content.text if hasattr(content, "text") else str(content))


async def _index(user: str) -> None:
    """Index ``user``'s files now (fulltextsearch otherwise indexes from cron)."""
    with anyio.fail_after(300):
        proc = await anyio.run_process(
            ["docker", "compose", "exec", "-T", "-u", "www-data", "app", "php", "occ"]
            + ["fulltextsearch:index", json.dumps({"user": user}), "--no-readline"],
            check=False,
        )
    assert proc.returncode == 0, (
        f"occ fulltextsearch:index failed:\n{proc.stdout.decode()}\n"
        f"{proc.stderr.decode()}"
    )


@pytest.fixture
async def fulltextsearch_available(
    nc_client: NextcloudClient, nc_mcp_client: ClientSession
) -> None:
    """Skip unless Nextcloud says Full Text Search indexes files.

    fulltextsearch advertises ``capabilities.fulltextsearch.providers``, its
    configured content providers. Once that lists ``files`` a missing Unified
    Search provider is a failure, not a reason to skip.
    """
    caps = (await nc_client.capabilities())["ocs"]["data"]["capabilities"]
    content_providers = caps.get("fulltextsearch", {}).get("providers", [])
    if "files" not in [p.get("id") for p in content_providers]:
        pytest.skip("Nextcloud Full Text Search is not set up for files")
    data = _json(await nc_mcp_client.call_tool("nc_search_list_providers", {}))
    assert "fulltextsearch" in [p["id"] for p in data["providers"]]


async def _wait_until_searchable(session: ClientSession, term: str) -> None:
    """Wait for the indexed file to show up in fulltextsearch.

    ``occ fulltextsearch:index`` returns before the backend makes the document
    searchable (Elasticsearch refreshes about once a second), so a search sent
    straight away can miss it.
    """
    args = {"term": term, "providers": ["fulltextsearch"]}
    with anyio.fail_after(30):
        while True:
            data = _json(await session.call_tool("nc_search", args))
            if data["results"][0]["entries"]:
                return
            await anyio.sleep(0.5)


@pytest.fixture
async def content_only_file(
    fulltextsearch_available, nc_client: NextcloudClient, nc_mcp_client: ClientSession
):
    token = uuid.uuid4().hex[:10]
    term = f"qorvanthe{token}"
    folder = f"Fulltext search {token}"
    path = f"{folder}/plain notes.txt"
    await nc_client.webdav.create_directory(folder)
    await nc_client.webdav.write_file(
        path, f"the body mentions {term} only here".encode(), "text/plain"
    )
    await _index(nc_client.username)
    await _wait_until_searchable(nc_mcp_client, term)
    yield term, f"/{path}"
    try:
        await nc_client.webdav.delete_resource(folder)
    except Exception:  # cleanup is best effort
        logger.debug("Could not delete %s", folder, exc_info=True)


async def test_content_match_opens_with_webdav(
    nc_mcp_client: ClientSession, content_only_file
):
    term, path = content_only_file
    data = _json(
        await nc_mcp_client.call_tool(
            "nc_search", arguments={"term": term, "providers": ["fulltextsearch"]}
        )
    )
    (group,) = data["results"]
    assert group["provider_id"] == "fulltextsearch"
    assert group["error"] is None
    (entry,) = group["entries"]
    assert entry["path"] == path
    assert entry["source"] == "files"
    assert term in entry["excerpt"]
    assert entry["document_title"] == path.lstrip("/")

    read = _json(
        await nc_mcp_client.call_tool("nc_webdav_read_file", arguments={"path": path})
    )
    assert term in read["content"]


async def test_default_is_fulltextsearch_alone_when_installed(
    nc_mcp_client: ClientSession, content_only_file
):
    term, path = content_only_file
    data = _json(await nc_mcp_client.call_tool("nc_search", arguments={"term": term}))
    (group,) = data["results"]
    assert group["provider_id"] == "fulltextsearch"
    assert [e["path"] for e in group["entries"]] == [path]


async def test_files_provider_misses_a_content_only_match(
    nc_mcp_client: ClientSession, content_only_file
):
    term, _ = content_only_file
    data = _json(
        await nc_mcp_client.call_tool(
            "nc_search", arguments={"term": term, "providers": ["files"]}
        )
    )
    (group,) = data["results"]
    assert group["error"] is None
    assert group["entries"] == []
