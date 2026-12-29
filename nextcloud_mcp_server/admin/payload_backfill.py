"""One-shot payload backfill admin endpoint (design §10.2).

``POST /api/v1/admin/payload-backfill`` walks the collection and adds default
values for any *missing* decomposition payload keys (so existing corpora gain
them without a re-index), then upserts the collection-metadata sentinel.

Scope: this backfills the cheap, deployment-level scalar keys
(``processor_version``, ``pipeline_tier``, ``embedding_identity``) only.
``parsed_at`` is per-document state (the local processor sets it at index time),
not a deployment-level scalar, so it is intentionally not backfilled. It also
deliberately does NOT synthesize ``acl_hash`` — a correct value needs
per-document share enumeration (a separate job), and writing a placeholder
``acl_hash`` would be unsafe to pre-filter on. The query-side ACL pre-filter
therefore stays disabled until a real ACL backfill runs (see
``ACL_PREFILTER_ENABLED``).
"""

from __future__ import annotations

import logging

from starlette.requests import Request
from starlette.responses import JSONResponse

from nextcloud_mcp_server.api.management import (
    AdminScopeRequired,
    require_admin_scope,
)
from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.providers import get_provider
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.collection_metadata import env_default_metadata
from nextcloud_mcp_server.vector.store import IsEmpty, PayloadUpdate
from nextcloud_mcp_server.vector.store.factory import get_vector_store

logger = logging.getLogger(__name__)


async def handle_payload_backfill(request: Request) -> JSONResponse:
    # require_admin_scope authenticates via the OAuth token verifier; in
    # BasicAuth-only deployments there is no oauth_context, so surface a clean
    # 404 rather than a confusing 401 from the broad except below.
    if getattr(request.app.state, "oauth_context", None) is None:
        return JSONResponse(
            {"error": "admin API requires an OAuth-capable deployment"},
            status_code=404,
        )
    try:
        await require_admin_scope(request)
    except AdminScopeRequired:
        return JSONResponse({"error": "admin scope required"}, status_code=403)
    except Exception:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    settings = get_settings()
    if not settings.vector_sync_enabled:
        return JSONResponse({"error": "vector sync disabled"}, status_code=404)

    store = await get_vector_store()
    collection = settings.get_collection_name()
    meta = env_default_metadata(settings)

    # Deployment-level scalar defaults (safe to set only where missing).
    defaults = {
        payload_keys.PROCESSOR_VERSION: "backfill",
        payload_keys.PIPELINE_TIER: "fast",
        payload_keys.EMBEDDING_IDENTITY: meta["embedding_identity"],
    }
    # One batched store call: one update per key, each limited to the chunks
    # missing that key (don't clobber existing values).
    #
    # The batch is reported as a whole, not per key: when the call raises, the
    # store may already have applied some of the updates (for example a
    # client timeout while the server still runs the batch), so no key can be
    # reported as untouched. Every key is marked ``unconfirmed``
    # instead. Re-running the backfill is safe: each update only writes where
    # its key is still empty, so keys that were written are left alone.
    updates = [
        PayloadUpdate({key: value}, filter=IsEmpty(key))
        for key, value in defaults.items()
    ]
    applied: dict[str, str] = {}
    batch_error: str | None = None
    try:
        await store.update_payloads(updates)
        applied = dict.fromkeys(defaults, "set-where-missing")
    except Exception as e:
        logger.warning("payload backfill failed: %s", e)
        batch_error = str(e)
        applied = dict.fromkeys(defaults, "unconfirmed")

    # Upsert the collection-metadata sentinel so query-path metadata reads work
    # for this collection even without a control plane.
    sentinel_ok = True
    try:
        dimension = get_provider().get_dimension()
        await store.set_collection_metadata(
            {
                "embedding_identity": meta["embedding_identity"],
                "chunking_config": meta["chunking_config"],
                "dimension": dimension,
            }
        )
    except Exception as e:
        sentinel_ok = False
        logger.warning("sentinel upsert failed during backfill: %s", e)

    return JSONResponse(
        {
            "status": "ok",
            "collection": collection,
            "keys_applied": applied,
            # All-or-nothing report for the one batched call: ``None`` when it
            # succeeded, else the error. Keys may be partly written; re-run.
            "keys_error": batch_error,
            "sentinel_upserted": sentinel_ok,
        }
    )
