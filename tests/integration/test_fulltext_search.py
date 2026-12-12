"""End-to-end tests for ``nc_webdav_fulltext_search`` against a real search index.

Runs the tool through the single-user ``mcp`` service (as ``admin``) against a
Nextcloud ``app`` with ``fulltextsearch``, ``files_fulltextsearch`` and
``fulltextsearch_elasticsearch`` backed by the ``elasticsearch`` service. The
apps are installed and pointed at Elasticsearch by
``app-hooks/post-installation/15-setup-fulltextsearch.sh``.

Requires the ``fulltextsearch`` + ``single-user`` compose profiles:

    docker compose --profile fulltextsearch --profile single-user up --build -d
    uv run pytest -m integration tests/integration/test_fulltext_search.py -v

Skips the whole module when the instance does not advertise the
``fulltextsearch`` capability, so it is a no-op outside that stack.

Indexing is asynchronous in Nextcloud (a cron job drains the queue), so each
test indexes its users explicitly with ``occ fulltextsearch:index`` after
writing its files.
"""

import json
import os
import subprocess
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx2 import BasicAuth
from mcp import ClientSession
from nextcloud_client import NextcloudClient

pytestmark = [pytest.mark.integration]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOL = "nc_webdav_fulltext_search"


def _occ(*args: str) -> str:
    """Run ``occ`` in the ``app`` container as the web server user."""
    proc = subprocess.run(
        ["docker", "compose", "exec", "-T", "-u", "www-data", "app", "php", "occ"]
        + list(args),
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, f"occ {args} failed:\n{proc.stdout}\n{proc.stderr}"
    return proc.stdout


def _index(*users: str) -> None:
    for user in users:
        _occ("fulltextsearch:index", json.dumps({"user": user}), "--no-readline")


async def _search(session: ClientSession, **args: Any) -> dict[str, Any]:
    result = await session.call_tool(_TOOL, args)
    text = result.content[0].text if result.content else "<no content>"
    if result.is_error:
        raise AssertionError(f"{_TOOL} returned an error: {text}")
    return json.loads(text)


def _paths(data: dict[str, Any]) -> list[str]:
    return sorted(r["path"].strip("/") for r in data["results"])


@pytest.fixture(scope="module")
async def fulltextsearch_available(anyio_backend, nc_client: NextcloudClient) -> None:
    caps = (await nc_client.capabilities())["ocs"]["data"]["capabilities"]
    if "fulltextsearch" not in caps:
        pytest.skip(
            "fulltextsearch capability not advertised "
            "(start the stack with --profile fulltextsearch)"
        )


@pytest.fixture
async def alice(
    test_users_setup, fulltextsearch_available
) -> AsyncGenerator[NextcloudClient, Any]:
    client = NextcloudClient(
        base_url=os.environ["NEXTCLOUD_HOST"],
        username="alice",
        auth=BasicAuth("alice", test_users_setup["alice"]["password"]),
        password=test_users_setup["alice"]["password"],
    )
    try:
        yield client
    finally:
        await client._client.aclose()


@pytest.fixture
async def corpus(
    nc_client: NextcloudClient, alice: NextcloudClient
) -> AsyncGenerator[dict[str, str], Any]:
    """Files carrying one unique token, in admin's and alice's trees.

    admin: ``<dir>/docs/report.txt`` and ``<dir>/other/notes.txt``.
    alice: ``<dir>/private.txt`` (not shared) and ``<dir>/shared.txt`` (shared
    with admin, read-only). Both users are indexed before the test runs.
    """
    suffix = uuid.uuid4().hex[:8]
    token = f"quokka{suffix}"
    base = f"fts_e2e_{suffix}"

    await nc_client.webdav.create_directory(base)
    await nc_client.webdav.create_directory(f"{base}/docs")
    await nc_client.webdav.create_directory(f"{base}/other")
    await nc_client.webdav.write_file(
        f"{base}/docs/report.txt",
        f"Quarterly report. The {token} budget grew by ten percent.".encode(),
        "text/plain",
    )
    await nc_client.webdav.write_file(
        f"{base}/other/notes.txt",
        f"Meeting notes mention {token} once.".encode(),
        "text/plain",
    )
    await alice.webdav.create_directory(base)
    await alice.webdav.write_file(
        f"{base}/private.txt",
        f"Alice keeps {token} to herself.".encode(),
        "text/plain",
    )
    await alice.webdav.write_file(
        f"{base}/shared.txt",
        f"Alice shares {token} with admin.".encode(),
        "text/plain",
    )
    await alice.sharing.create_share(
        path=f"/{base}/shared.txt", share_with="admin", share_type=0, permissions=1
    )
    _index("admin", "alice")
    try:
        yield {"token": token, "base": base}
    finally:
        await nc_client.webdav.delete_resource(base)
        await alice.webdav.delete_resource(base)


async def test_finds_own_and_shared_files_by_content(
    nc_mcp_client: ClientSession, corpus: dict[str, str]
) -> None:
    data = await _search(nc_mcp_client, query=corpus["token"])

    paths = _paths(data)
    base = corpus["base"]
    assert f"{base}/docs/report.txt" in paths
    assert f"{base}/other/notes.txt" in paths
    # Received shares are mounted at the recipient's root by basename.
    assert any(p.endswith("shared.txt") for p in paths), paths
    # alice's unshared file is in the index, but not visible to admin.
    assert not any(p.endswith("private.txt") for p in paths), paths

    report = next(r for r in data["results"] if r["path"].endswith("report.txt"))
    assert corpus["token"] in report["excerpt"]
    assert report["name"] == "report.txt"
    assert isinstance(report["file_id"], int)
    assert data["page"] == 1
    assert data["has_more"] is False


async def test_path_filter_keeps_only_that_folder(
    nc_mcp_client: ClientSession, corpus: dict[str, str]
) -> None:
    base = corpus["base"]
    data = await _search(nc_mcp_client, query=corpus["token"], path=f"/{base}/docs")
    assert _paths(data) == [f"{base}/docs/report.txt"]

    # A prefix of a folder name is not that folder.
    data = await _search(nc_mcp_client, query=corpus["token"], path=f"{base}/doc")
    assert data["results"] == []


async def test_paging_walks_every_hit_once(
    nc_mcp_client: ClientSession, corpus: dict[str, str]
) -> None:
    """3 visible hits (report, notes, shared): pages of 2 then 1."""
    first = await _search(nc_mcp_client, query=corpus["token"], limit=2, page=1)
    second = await _search(nc_mcp_client, query=corpus["token"], limit=2, page=2)

    assert len(first["results"]) == 2
    assert first["has_more"] is True
    assert len(second["results"]) == 1
    assert second["has_more"] is False
    ids = {r["file_id"] for r in first["results"] + second["results"]}
    assert len(ids) == 3


async def test_file_deleted_after_indexing_is_dropped(
    nc_mcp_client: ClientSession, nc_client: NextcloudClient, corpus: dict[str, str]
) -> None:
    """The index still returns it; resolving the id finds nothing, so it is dropped."""
    base = corpus["base"]
    await nc_client.webdav.delete_resource(f"{base}/other/notes.txt")

    data = await _search(nc_mcp_client, query=corpus["token"])
    paths = _paths(data)
    assert f"{base}/docs/report.txt" in paths
    assert f"{base}/other/notes.txt" not in paths


async def test_no_match_returns_empty_with_message(
    nc_mcp_client: ClientSession, fulltextsearch_available: None
) -> None:
    data = await _search(nc_mcp_client, query=f"nomatch{uuid.uuid4().hex}")
    assert data["results"] == []
    assert data["message"]
