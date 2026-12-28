"""The backend-neutral store factory (ADR-047)."""

from unittest.mock import AsyncMock, patch

import pytest

from nextcloud_mcp_server.vector.store import factory

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset():
    yield
    factory.set_vector_store_override(None)


async def test_qdrant_backend_builds_the_qdrant_store():
    sentinel = object()
    with patch(
        "nextcloud_mcp_server.vector.store.qdrant.get_qdrant_store",
        AsyncMock(return_value=sentinel),
    ):
        assert await factory.get_vector_store() is sentinel


async def test_override_wins_and_resets():
    fake = object()
    factory.set_vector_store_override(fake)  # type: ignore[arg-type]
    assert await factory.get_vector_store() is fake
    factory.set_vector_store_override(None)
    assert factory._override is None


def test_image_vector_ready_follows_the_store():
    with patch(
        "nextcloud_mcp_server.vector.store.qdrant.image_vector_ready",
        return_value=True,
    ):
        assert factory.image_vector_ready() is True
