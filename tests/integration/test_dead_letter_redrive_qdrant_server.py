"""Dead-letter re-drive (Deck card #523) against a real Qdrant server.

The unit tests run the re-drive on an in-memory fake that evaluates any
``MatchValue``. A server in strict mode rejects a filter on a field without a
payload index, which is why only ``is_placeholder``, ``dead_letter`` and
``doc_type`` go to Qdrant and the rest is applied per page. This test proves
that split on a strict-mode collection with the indexes the startup migration
creates, writes the markers through the real ``mark_dead_letter`` /
``record_index_failure`` path, and checks that a re-driven document is no
longer ``is_dead_lettered``.

Skips when no Qdrant server answers on localhost:6333.
"""

import os
import uuid

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as m

from nextcloud_mcp_server.vector import dead_letter
from nextcloud_mcp_server.vector.store import factory
from nextcloud_mcp_server.vector.store.qdrant.client import _PAYLOAD_INDEX_FIELDS
from nextcloud_mcp_server.vector.store.qdrant.store import QdrantVectorStore

pytestmark = pytest.mark.integration

_URL = os.getenv("QDRANT_TEST_URL", "http://localhost:6333")
_API_KEY = os.getenv("QDRANT_API_KEY", "my_secret_api_key")
_DIM = 4
ETAG = "etag-1"
SIG = "sig-1"
OUTAGE_AT = 1_700_000_000
LATER_AT = 1_700_500_000


@pytest.fixture
async def server_collection(mocker):
    client = AsyncQdrantClient(url=_URL, api_key=_API_KEY, https=False)
    try:
        await client.get_collections()
    except Exception as e:  # noqa: BLE001 - no server: skip, not fail
        await client.close()
        pytest.skip(f"no Qdrant server at {_URL}: {e}")
    name = f"redrive_{uuid.uuid4().hex[:8]}"
    await client.create_collection(
        name,
        vectors_config={"dense": m.VectorParams(size=_DIM, distance=m.Distance.COSINE)},
        sparse_vectors_config={"sparse": m.SparseVectorParams()},
        # Reject filters on unindexed fields, as Qdrant Cloud does.
        strict_mode_config=m.StrictModeConfig(
            enabled=True,
            unindexed_filtering_retrieve=False,
            unindexed_filtering_update=False,
        ),
    )
    for field, schema in _PAYLOAD_INDEX_FIELDS.items():
        await client.create_payload_index(
            name, field_name=field, field_schema=schema, wait=True
        )
    mocker.patch.object(factory, "_override", QdrantVectorStore(client, name))
    settings = mocker.MagicMock()
    settings.get_collection_name.return_value = name
    settings.vector_sync_max_index_failures = 3
    mocker.patch.object(dead_letter, "get_settings", return_value=settings)
    provider = mocker.MagicMock()
    provider.get_dimension.return_value = _DIM
    mocker.patch.object(dead_letter, "get_provider", return_value=provider)
    yield client, name
    await client.delete_collection(name)
    await client.close()


async def _terminal(mocker, doc_id, reason, failed_at, path, doc_type="file"):
    mocker.patch.object(dead_letter.time, "time", return_value=failed_at)
    await dead_letter.mark_dead_letter(
        doc_id, doc_type, ETAG, SIG, reason, file_path=path
    )


async def _count(client, name) -> int:
    return (await client.count(name, exact=True)).count


async def test_strict_mode_rejects_an_unindexed_filter(server_collection):
    """Guard for the premise: if this server accepted a ``reason`` filter, the
    test below would not prove the indexed/unindexed split."""
    client, name = server_collection
    with pytest.raises(Exception):  # noqa: B017 - server error type varies
        await client.scroll(
            name,
            scroll_filter=m.Filter(
                must=[m.FieldCondition(key="reason", match=m.MatchValue(value="x"))]
            ),
        )


async def test_redrive_on_a_strict_mode_server(server_collection, mocker):
    client, name = server_collection
    await _terminal(mocker, "1", "error", OUTAGE_AT, "/Archive/Scans/a.pdf")
    await _terminal(mocker, "2", "error", OUTAGE_AT + 60, "/Archive/Scans/b.pdf")
    await _terminal(mocker, "3", "timeout", OUTAGE_AT, "/Archive/Scans/c.pdf")
    await _terminal(mocker, "4", "error", LATER_AT, "/Archive/Scans/d.pdf")
    await _terminal(mocker, "5", "error", OUTAGE_AT, None, doc_type="note")
    # A soft marker (still counting failures) in the window must survive.
    mocker.patch.object(dead_letter.time, "time", return_value=OUTAGE_AT)
    parked = await dead_letter.record_index_failure(
        "6", "file", ETAG, SIG, "error", file_path="/Archive/Scans/e.pdf"
    )
    assert parked is False
    assert await _count(client, name) == 6
    window = {
        "reason": "error",
        "failed_after": OUTAGE_AT,
        "failed_before": OUTAGE_AT + 3600,
        "doc_type": "file",
        "path_prefix": "/Archive/Scans/",
    }

    dry = await dead_letter.redrive_dead_letters(**window, batch_size=1)
    assert dry["dry_run"] is True
    assert (dry["matched"], dry["deleted"]) == (2, 0)
    assert sorted(s["doc_id"] for s in dry["sample"]) == ["1", "2"]
    assert await _count(client, name) == 6

    real = await dead_letter.redrive_dead_letters(**window, dry_run=False, batch_size=1)
    assert (real["matched"], real["deleted"]) == (2, 2)
    assert await _count(client, name) == 4

    assert not await dead_letter.is_dead_lettered("1", "file", ETAG, SIG)
    assert not await dead_letter.is_dead_lettered("2", "file", ETAG, SIG)
    for doc_id, doc_type in (("3", "file"), ("4", "file"), ("5", "note")):
        assert await dead_letter.is_dead_lettered(doc_id, doc_type, ETAG, SIG)
