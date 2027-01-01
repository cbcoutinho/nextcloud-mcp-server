"""``GET /internal/vector-store/status``: which store the server uses (Deck #2699).

The route exists only when vector sync is enabled and
``VECTOR_STORE_STATUS_TOKEN`` is set; a request must carry that token as a
bearer. It reads only through a store the process has already opened
(:func:`opened_vector_store`), so a request never creates a client,
collection or table, runs no store setup and takes no store lock. It makes one
bounded read, ``get_collection_metadata()``, within :data:`READ_LIMIT_SECONDS`.
No probe calls it.
"""

from __future__ import annotations

import hmac
import logging
import time
from urllib.parse import urlsplit, urlunsplit

import anyio
import anyio.to_thread
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from nextcloud_mcp_server.config import get_settings

logger = logging.getLogger(__name__)

PATH = "/internal/vector-store/status"
READ_LIMIT_SECONDS = 5.0
"""The whole request's store work stays within this limit."""
STORE_NOT_OPEN = "StoreNotOpen"
# An abandoned read keeps its slot until its thread ends, so hung reads must not
# use up anyio's shared thread limiter. Two slots: one stuck thread still leaves
# one for a store that recovered.
_read_limiter = anyio.CapacityLimiter(2)


def public_location(location: str | None) -> str | None:
    """``location`` without userinfo, query string or fragment."""
    if not location:
        return location
    parts = urlsplit(location)
    if not parts.scheme or not parts.netloc:
        # A local path or ``:memory:``: no credential part to strip.
        return location.split("?", 1)[0].split("#", 1)[0]
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _configured(settings) -> dict[str, str | None]:
    if settings.vector_backend == "lance":
        return {
            "backend": "lance",
            "location": public_location(settings.lance_table_uri),
            "collection": None,
        }
    return {
        "backend": "qdrant",
        "location": public_location(settings.qdrant_url or settings.qdrant_location),
        "collection": settings.get_collection_name(),
    }


async def _read(store) -> None:
    """One metadata read. A blocking read (Lance) runs in a thread that a
    cancel scope abandons, so the limit holds while the thread still runs."""
    blocking = getattr(store, "blocking_metadata_read", None)
    if callable(blocking):
        await anyio.to_thread.run_sync(
            blocking, abandon_on_cancel=True, limiter=_read_limiter
        )
    else:
        await store.get_collection_metadata()


async def read_status() -> dict[str, object]:
    """The status body; never raises for a store failure."""
    # Lazy: building the app must not import the vector store package
    # (tests/unit/test_core_import_boundary.py).
    from nextcloud_mcp_server.vector.store.factory import (  # noqa: PLC0415
        opened_vector_store,
    )

    body: dict[str, object] = {**_configured(get_settings())}
    store = opened_vector_store()
    if store is None:
        body.update(read="error", error=STORE_NOT_OPEN, elapsed_ms=0)
        return body
    started = time.monotonic()
    read, error = "ok", None
    try:
        with anyio.fail_after(READ_LIMIT_SECONDS):
            await _read(store)
    except TimeoutError:
        read = "timeout"
    except Exception as exc:  # noqa: BLE001 -- reported by class name only
        read, error = "error", type(exc).__name__
        logger.info("vector store status read failed: %s", error)
    body.update(
        read=read,
        error=error,
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )
    return body


async def vector_store_status(request: Request) -> Response:
    token = get_settings().vector_store_status_token or ""
    provided = request.headers.get("authorization", "").encode("utf-8")
    expected = f"Bearer {token}".encode("utf-8")
    if not token or not hmac.compare_digest(provided, expected):
        return Response(status_code=401)
    return JSONResponse(await read_status())


def vector_store_status_routes(settings) -> list[Route]:
    """The route when vector sync is on and the token is set, else none."""
    if not (settings.vector_sync_enabled and settings.vector_store_status_token):
        return []
    return [Route(PATH, vector_store_status, methods=["GET"])]
