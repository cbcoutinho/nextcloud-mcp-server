"""httpx2 client and transport factories for Nextcloud connections.

TLS verification and keep-alive are explicit arguments here. The MCP server
fills them from its configuration (``NEXTCLOUD_VERIFY_SSL``,
``NEXTCLOUD_CA_BUNDLE``, ``NEXTCLOUD_HTTP_KEEPALIVE``) in
``nextcloud_mcp_server.http``.
"""

import asyncio
from collections.abc import Callable, Hashable, Mapping
from types import MappingProxyType
from typing import Any, TypeVar
from weakref import WeakKeyDictionary

import httpx2

#: Sent on every request to Nextcloud. A non-browser client identifies itself
#: with ``OCS-APIRequest: true``. OCS routes refuse requests without it
#: (``meta.statuscode: 997``). It also exempts app routes from the CSRF check.
#: On ``#[CORS]`` app routes it stops ``CORSMiddleware`` from logging the
#: session out and re-authenticating, which is the path that 404s Tables v1 on
#: Nextcloud 33 (GH #1664). This is the only place the header is spelled, and
#: per-request headers merge over it. The mapping is read-only for the same
#: reason as ``ocs.OCS_REQUEST_HEADERS``: every client shares this one object.
NEXTCLOUD_DEFAULT_HEADERS: Mapping[str, str] = MappingProxyType(
    {"OCS-APIRequest": "true"}
)


def nextcloud_httpx_client(**kwargs: Any) -> httpx2.AsyncClient:
    """Create an httpx2.AsyncClient that sends ``NEXTCLOUD_DEFAULT_HEADERS``.

    The default headers are client defaults, and caller-supplied ``headers``
    are merged over them.

    This factory is Nextcloud-specific. Build clients for other services
    (Qdrant, the embedding gateway, document processors, ...) with
    ``httpx2.AsyncClient`` directly. The configured OIDC provider is the one
    sanctioned exception: it shares Nextcloud's TLS settings and ignores the
    extra header.

    Args:
        **kwargs: Forwarded to ``httpx2.AsyncClient()``.
    """
    # httpx2.Headers: case-insensitive override, and accepts every header shape
    # httpx2 does (mapping, Headers, list of tuples).
    headers = httpx2.Headers(NEXTCLOUD_DEFAULT_HEADERS)
    headers.update(kwargs.get("headers") or {})
    kwargs["headers"] = headers
    return httpx2.AsyncClient(**kwargs)


#: Default cap on open connections in one Nextcloud transport. A transport is
#: shared by every client on the event loop (see ``loop_shared``), so this caps
#: the whole process, not one user: httpx2's own default (100 connections, 20
#: kept alive) would queue concurrent users on the pool timeout.
DEFAULT_MAX_CONNECTIONS = 200


def nextcloud_httpx_transport(
    *,
    keepalive: bool = True,
    max_connections: int = DEFAULT_MAX_CONNECTIONS,
    **kwargs: Any,
) -> httpx2.AsyncHTTPTransport:
    """Create an httpx2.AsyncHTTPTransport for Nextcloud.

    The pool opens up to ``max_connections`` connections and, with keep-alive
    on, may keep every one of them for reuse. With ``keepalive=False`` the
    transport is built with ``max_keepalive_connections=0``, so every request
    opens a fresh connection instead of reusing a pooled keep-alive one. This
    stops a truncated or desynced response from poisoning a pooled connection
    and silently returning empty bytes on later reads (see #965). A
    caller-supplied ``limits`` kwarg takes precedence.

    Args:
        keepalive: Whether pooled connections may be reused.
        max_connections: Cap on open connections in the pool.
        **kwargs: Forwarded to ``httpx2.AsyncHTTPTransport()``.
    """
    kwargs.setdefault(
        "limits",
        httpx2.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_connections if keepalive else 0,
        ),
    )
    return httpx2.AsyncHTTPTransport(**kwargs)


T = TypeVar("T")

#: Connection pools shared by every Nextcloud client built on one event loop.
#: Keyed by loop because pooled connections belong to the loop that opened
#: them; a loop that goes away takes its pools with it.
_POOLS: "WeakKeyDictionary[asyncio.AbstractEventLoop, dict[Hashable, Any]]" = (
    WeakKeyDictionary()
)


def loop_shared(key: Hashable, make: Callable[[], T]) -> T:
    """Return the pool stored under *key* for the running loop, making it once.

    The multi-user modes build a client per request; sharing the pool keeps
    the TLS handshake and SSL context off every call. Only connections are
    shared -- credentials, headers and cookies stay with each client and
    request. The key carries every setting the pool was built with. Without
    a running loop (a client built in sync code) there is nothing to share
    with, so the caller gets a fresh one.

    shortcut: pools are never evicted while their loop lives. In production
    the key is stable (the server caches its TLS settings), so this is one
    pool per setting. A path that rebuilds an ``SSLContext`` each time
    (``_clear_settings_caches`` in tests, a CLI override) leaves the old pool
    behind until the loop ends.
    """
    # asyncio, not anyio: pooled connections belong to an asyncio loop, and
    # anyio exposes no loop object to key on. Under another anyio backend no
    # asyncio loop runs, so each client keeps its own pool, as before.
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return make()
    pools = _POOLS.setdefault(loop, {})
    if key not in pools:
        pools[key] = make()
    return pools[key]


class Unclosable:
    """A shared session that a client's ``close()`` must not close.

    Delegates everything to *session* except ``close``/``aclose``: the pool
    outlives each per-request client, and one client closing it -- caldav
    also does so on its own when it retries a 401 -- would break every other
    user's requests.
    """

    def __init__(self, session: Any) -> None:
        self._session = session

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    async def close(self) -> None:
        # The shared pool outlives every per-request client.
        return None

    async def aclose(self) -> None:
        # The shared pool outlives every per-request client.
        return None
