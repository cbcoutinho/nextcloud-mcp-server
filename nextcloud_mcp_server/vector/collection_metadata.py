"""Per-collection metadata: embedding identity + chunking config (design §10.1).

The query path needs to know which embedding produced a collection's vectors
(``embedding_identity``) and how it was chunked (``chunking_config``) so it can
request the matching embedding at lookup time. Two sources, selected by
``COLLECTION_METADATA_SOURCE``:

- ``qdrant`` — a sentinel point (deterministic UUID, normalisable non-zero dense
  vector) stored inside the collection. Works for any Qdrant deployment, so
  self-hosters benefit even without a control plane.
- ``api`` — an HTTP GET against the control plane
  (``/v1/qdrant-collections/{name}/metadata``).

On a missing/unreadable sentinel the query path logs a warning and falls back to
the environment-configured defaults — matching today's monolith behavior, so
query availability is preserved (design §10.1).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import httpx2

from nextcloud_mcp_server.user_agent import service_httpx_client

from ..config import Settings, get_settings
from .payload_keys import EMBEDDING_IDENTITY  # noqa: F401 — re-exported for the stores

if TYPE_CHECKING:
    from .store.protocol import VectorStore

logger = logging.getLogger(__name__)

# Deterministic sentinel point id (design §10.1). Carries collection metadata
# and never matches a search (no user_id/doc_id/doc_type payload to match).
# The nil UUID is used deliberately: real chunk point ids are UUID5s derived
# from (namespace, doc_id, chunk_index), so the all-zero id can never collide
# with a content point — and it is trivially recognisable in Qdrant's UI.
SENTINEL_POINT_ID = "00000000-0000-0000-0000-000000000000"

# Sentinel payload keys.
CHUNKING_CONFIG = "chunking_config"
IS_SENTINEL = "is_sentinel"


def build_embedding_identity(settings: Settings | None = None) -> str:
    """The embedding identity for locally-produced vectors — the single source of
    truth for the identity stamped on chunk points, the collection sentinel, the
    admin backfill, and the cross-user dedup comparison, so all four agree.

    It is the active dense embedding MODEL name, widened by the requested
    Matryoshka width when one is set (``get_embedding_identity``): the gateway and
    query path route on it, matching the collection-name derivation, and a model
    switch — or a width switch, which likewise changes the vector length — changes
    it so the dedup lookup misses and forces a re-embed. It is orthogonal to
    keyword-vs-hybrid — keyword documents share this collection and carry the same
    model identity (they simply omit the dense vector), so both modes dedup in one
    identity space. The keyword/hybrid distinction is tracked separately by
    ``payload_keys.INDEX_MODE``. This MUST be produced identically everywhere the
    identity is written OR compared (Deck #509).
    """
    s = settings or get_settings()
    return s.get_embedding_identity()


def env_default_metadata(settings: Settings | None = None) -> dict[str, Any]:
    """Metadata derived purely from environment config — the fallback when no
    sentinel/API metadata is available."""
    s = settings or get_settings()
    return {
        "embedding_identity": build_embedding_identity(s),
        "chunking_config": {
            "chunk_size": s.document_chunk_size,
            "chunk_overlap": s.document_chunk_overlap,
            # Full chunker config so a collection records exactly what produced
            # its vectors — the density reference the €/GiB rate is pinned to
            # (Deck #636). Bump ``version`` on any chunker behaviour change.
            "page_aware": s.document_chunk_page_aware,
            "page_pack": s.document_chunk_page_pack,
            "version": s.chunking_config_version,
        },
    }


async def _read_from_api(
    api_url: str,
    collection_name: str,
    *,
    client: httpx2.AsyncClient | None = None,
) -> dict[str, Any] | None:
    """GET the control-plane metadata for a collection.

    ``client`` lets the caller pass a shared, lifespan-managed
    :class:`httpx2.AsyncClient`; when omitted we create a short-lived one.

    Auth note: the control-plane metadata endpoint is currently unauthenticated
    (read-only collection identity, no tenant secrets), matching the gateway's
    present state. When the control plane gains M2M auth this should reuse the
    same OIDC credentials as ``GatewayTokenProvider`` (design §10.2).
    """
    url = f"{api_url.rstrip('/')}/v1/qdrant-collections/{collection_name}/metadata"

    async def _do(c: httpx2.AsyncClient) -> dict[str, Any] | None:
        resp = await c.get(url)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    if client is not None:
        return await _do(client)
    # httpx2 verifies TLS by default (verify=True); stated here to be explicit.
    async with service_httpx_client(
        timeout=httpx2.Timeout(10.0, connect=5.0), verify=True
    ) as owned:
        return await _do(owned)


async def read_collection_metadata(
    store: VectorStore,
    collection_name: str,
    settings: Settings | None = None,
    *,
    http_client: httpx2.AsyncClient | None = None,
) -> dict[str, Any]:
    """Read collection metadata from the configured source, falling back to env
    defaults on any miss/error (preserves query availability — §10.1).

    ``http_client`` is forwarded to the ``api`` source so callers on the query
    path can share a lifespan-managed client instead of opening one per read.
    The ``qdrant`` source reads the marker through the store's
    ``get_collection_metadata``.
    """
    s = settings or get_settings()
    meta: dict[str, Any] | None = None
    try:
        if s.collection_metadata_source == "api":
            # Defence-in-depth (robust under ``python -O``): __post_init__
            # guarantees the URL when COLLECTION_METADATA_SOURCE=api.
            if s.collection_metadata_api_url is None:
                raise ValueError(
                    "COLLECTION_METADATA_SOURCE=api requires "
                    "COLLECTION_METADATA_API_URL"
                )
            meta = await _read_from_api(
                s.collection_metadata_api_url, collection_name, client=http_client
            )
        else:
            meta = await store.get_collection_metadata()
    except Exception:
        logger.warning(
            "Collection metadata read failed for '%s' (source=%s); using env defaults",
            collection_name,
            s.collection_metadata_source,
        )

    if not meta or not meta.get("embedding_identity"):
        logger.warning(
            "Collection metadata missing for '%s' (source=%s); using env defaults",
            collection_name,
            s.collection_metadata_source,
        )
        return env_default_metadata(s)
    return meta
