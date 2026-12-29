"""Cached chunk text is not served to a former reader (GHSA-46vf-qgrw-9845).

``acl_principals`` keeps a reader until a scan releases them, and an owner
re-index carries it over to new text, so the index alone must not grant access.
Runs the real lookup, verifier and handler over an in-memory Qdrant; only the
Nextcloud client is a fake.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from httpx2 import ASGITransport, AsyncClient
from qdrant_client import AsyncQdrantClient, models
from starlette.applications import Starlette
from starlette.routing import Route

from nextcloud_mcp_server.api import visualization
from nextcloud_mcp_server.search.context import (
    get_chunk_with_context,
    indexed_chunks,
)
from nextcloud_mcp_server.vector.store.factory import set_vector_store_override
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore

pytestmark = pytest.mark.unit

SECRET = "written after the share was revoked"


def _http_error(status: int) -> httpx2.HTTPStatusError:
    request = httpx2.Request("GET", "http://nextcloud")
    return httpx2.HTTPStatusError(
        str(status), request=request, response=httpx2.Response(status, request=request)
    )


@pytest.fixture
async def index():
    """One point per shared type: owned by alice, bob still a recorded reader."""
    client = AsyncQdrantClient(":memory:")
    await client.create_collection(
        "test",
        vectors_config={
            "dense": models.VectorParams(size=2, distance=models.Distance.COSINE)
        },
    )
    ids = {"board_id": 3, "stack_id": 4, "collective_id": 5}
    await client.upsert(
        "test",
        points=[
            models.PointStruct(
                id=i,
                vector={"dense": [1.0, 0.0]},
                payload={
                    "doc_id": "7",
                    "doc_type": doc_type,
                    "user_id": "alice",
                    "owner_id": "alice",
                    "acl_principals": ["user:alice", "user:bob"],
                    "is_placeholder": False,
                    "chunk_index": 0,
                    "excerpt": SECRET,
                    **ids,
                },
            )
            for i, doc_type in enumerate(
                ("note", "deck_card", "collective_page", "file"), start=1
            )
        ],
    )
    set_vector_store_override(QdrantVectorStore(client, "test"))
    yield
    set_vector_store_override(None)
    await client.close()


def _nextcloud(username: str, error: Exception | None) -> MagicMock:
    """A client whose reads succeed, or all fail with ``error``."""
    client = MagicMock(username=username)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.notes.get_note = AsyncMock(return_value={"id": 7}, side_effect=error)
    client.deck.get_card = AsyncMock(return_value=MagicMock(), side_effect=error)
    client.collectives.get_pages = AsyncMock(
        return_value=[{"id": 7}], side_effect=error
    )
    # Files lists no such file for someone without access.
    client.webdav.file_accessible_by_id = AsyncMock(return_value=error is None)
    return client


@pytest.fixture
def fetch(index, mocker):
    async def _fetch(doc_type: str, client: MagicMock) -> httpx2.Response:
        for name, value in {
            "validate_token_and_get_user": (client.username, {}),
            "search_scope_refusal": None,
            "get_user_client_basic_auth": client,
            "list_accessible_owners": [client.username],
        }.items():
            mocker.patch.object(visualization, name, AsyncMock(return_value=value))
        app = Starlette(routes=[Route("/chunk", visualization.get_chunk_context)])
        app.state.oauth_context = {"config": {"nextcloud_host": "http://nextcloud"}}
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            return await http.get(
                f"/chunk?doc_type={doc_type}&doc_id=7&start=0&end=9&chunk_index=0"
            )

    return _fetch


SHARED_TYPES = pytest.mark.parametrize(
    "doc_type", ["note", "deck_card", "collective_page"]
)


@SHARED_TYPES
@pytest.mark.parametrize("status", [403, 404])
async def test_former_reader_is_refused(fetch, doc_type, status):
    # The index would still hand bob the text: only the live check stops it.
    [chunk] = await indexed_chunks("bob", None, "7", doc_type, ["excerpt"])
    assert chunk["excerpt"] == SECRET

    response = await fetch(doc_type, _nextcloud("bob", _http_error(status)))

    assert response.status_code == 404
    assert SECRET not in response.text


@SHARED_TYPES
async def test_current_reader_is_served(fetch, doc_type):
    response = await fetch(doc_type, _nextcloud("bob", None))

    assert response.status_code == 200
    assert response.json()["chunk_text"] == SECRET


@SHARED_TYPES
@pytest.mark.parametrize(("user", "status"), [("alice", 200), ("bob", 404)])
async def test_unchecked_access_serves_the_owner_only(fetch, doc_type, user, status):
    """Nextcloud answers 503: the same rule search results follow."""
    response = await fetch(doc_type, _nextcloud(user, _http_error(503)))

    assert response.status_code == status


async def test_file_is_refused_when_its_access_check_fails(index):
    client = SimpleNamespace(
        webdav=SimpleNamespace(
            file_accessible_by_id=AsyncMock(side_effect=_http_error(503))
        )
    )
    context = await get_chunk_with_context(
        nc_client=client,  # type: ignore[arg-type]
        user_id="bob",
        doc_id="7",
        doc_type="file",
        chunk_start=0,
        chunk_end=9,
        chunk_index=0,
        accessible_owners=["bob"],
    )
    assert context is None
