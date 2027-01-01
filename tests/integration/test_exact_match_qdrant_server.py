"""algorithm="exact" against a real Qdrant server (the compose ``qdrant`` profile).

The unit tests run the phrase filter on the in-memory client, which matches by
its own Python implementation. A server evaluates ``MatchPhrase`` against the
TEXT index built from ``_EXCERPT_INDEX`` (tokenizer, lowercasing, positions), so
this is where "every document containing the phrase" is actually proven, with
the index the startup migration creates.

It also checks the startup switch of an in-memory index to disk (Deck card
#2911): the same documents come back before and after.

Skips when no Qdrant server answers on localhost:6333.
"""

import os
import uuid

import anyio
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as m

from nextcloud_mcp_server.search import exact
from nextcloud_mcp_server.search.exact import ExactMatchAlgorithm
from nextcloud_mcp_server.vector.store.qdrant import QdrantVectorStore
from nextcloud_mcp_server.vector.store.qdrant.client import (
    _EXCERPT_INDEX,
    _PAYLOAD_INDEX_FIELDS,
)

pytestmark = pytest.mark.integration

_URL = os.getenv("QDRANT_TEST_URL", "http://localhost:6333")
_API_KEY = os.getenv("QDRANT_API_KEY", "my_secret_api_key")


def _point(i: int, text: str, **payload) -> m.PointStruct:
    return m.PointStruct(
        id=i,
        vector=[1.0, 0.0],
        payload={
            "doc_id": str(i),
            "doc_type": "file",
            "title": f"doc {i}",
            "excerpt": text,
            "user_id": "alice",
            "owner_id": "alice",
            "is_placeholder": False,
            "chunk_index": 0,
            "total_chunks": 1,
            **payload,
        },
    )


# The excerpt index as releases before Deck card #2911 created it.
_IN_MEMORY_EXCERPT_INDEX = _EXCERPT_INDEX.model_copy(update={"on_disk": None})


@pytest.fixture
async def server_collection(mocker, request):
    """A collection with the startup indexes; ``excerpt`` built from the
    indirect param when given (default: ``_EXCERPT_INDEX``)."""
    excerpt_index = getattr(request, "param", _EXCERPT_INDEX)
    client = AsyncQdrantClient(url=_URL, api_key=_API_KEY, https=False)
    try:
        await client.get_collections()
    except Exception as e:  # noqa: BLE001 - no server: skip, not fail
        await client.close()
        pytest.skip(f"no Qdrant server at {_URL}: {e}")
    name = f"exact_{uuid.uuid4().hex[:8]}"
    await client.create_collection(
        name, vectors_config=m.VectorParams(size=2, distance=m.Distance.COSINE)
    )
    # The indexes the startup migration creates, the excerpt one awaited here
    # so the test runs against the built index rather than a scan.
    for field, schema in {**_PAYLOAD_INDEX_FIELDS, "excerpt": excerpt_index}.items():
        await client.create_payload_index(
            name, field_name=field, field_schema=schema, wait=True
        )
    mocker.patch.object(
        exact,
        "get_vector_store",
        return_value=QdrantVectorStore(
            client, name, dense_dimension=None, exact_match_index=True
        ),
    )
    yield client, name
    await client.delete_collection(name)
    await client.close()


async def test_every_document_with_the_phrase_and_no_other(server_collection):
    client, name = server_collection
    matching = [
        _point(i, f"Re: scanning. Dear Jane Doe, letter {i}.") for i in range(1, 1101)
    ]
    others = [
        _point(5001, "Jane wrote to Doe"),  # both words, not the phrase
        _point(5002, "Doe, Jane"),  # reversed
        _point(5003, "nothing relevant"),
    ]
    await client.upsert(name, matching + others, wait=True)

    results = await ExactMatchAlgorithm().search("jane doe", "alice")

    assert len(results) == 1100
    assert not {"5001", "5002", "5003"} & {r.id for r in results}


async def test_phrase_matches_across_case_and_line_breaks(server_collection):
    client, name = server_collection
    await client.upsert(
        name,
        [_point(1, "MR JANE\nDOE"), _point(2, "jane   doe")],
        wait=True,
    )

    results = await ExactMatchAlgorithm().search("Jane Doe", "alice")

    assert {r.id for r in results} == {"1", "2"}


async def test_other_users_documents_are_not_matched(server_collection):
    client, name = server_collection
    await client.upsert(
        name,
        [_point(1, "Jane Doe"), _point(2, "Jane Doe", user_id="bob", owner_id="bob")],
        wait=True,
    )

    results = await ExactMatchAlgorithm().search("Jane Doe", "alice")

    assert [r.id for r in results] == ["1"]


async def _excerpt_params(client: AsyncQdrantClient, name: str):
    info = await client.get_collection(name)
    return info.payload_schema["excerpt"].params


@pytest.mark.parametrize("server_collection", [_IN_MEMORY_EXCERPT_INDEX], indirect=True)
async def test_in_memory_index_moves_to_disk_with_the_same_results(
    server_collection, mocker
):
    client, name = server_collection
    assert (await _excerpt_params(client, name)).on_disk is not True
    await client.upsert(
        name,
        [
            _point(1, "Minutes: the amber heron flew north."),
            _point(2, "AMBER HERON sighted twice"),
            _point(3, "heron, amber"),  # both words, not the phrase
        ],
        wait=True,
    )
    before = {r.id for r in await ExactMatchAlgorithm().search("amber heron", "alice")}
    assert before == {"1", "2"}

    store = QdrantVectorStore(
        client, name, dense_dimension=None, exact_match_index=True
    )
    await store.ensure_ready()
    with anyio.fail_after(60):
        while (await _excerpt_params(client, name)).on_disk is not True:
            await anyio.sleep(0.2)

    after = {r.id for r in await ExactMatchAlgorithm().search("amber heron", "alice")}
    assert after == before

    create = mocker.spy(client, "create_payload_index")
    await store.ensure_ready()
    create.assert_not_called()
