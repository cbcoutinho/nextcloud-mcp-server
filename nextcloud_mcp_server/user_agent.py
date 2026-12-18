"""The server's version and the ``User-Agent`` it sends on outbound HTTP.

Every outbound request identifies the server as ``Nextcloud MCP Server/<version>``,
so Nextcloud and ingress access logs can tell its traffic apart from any other
Python client (Deck card #2097). This is the only place the string is spelled:

- Nextcloud-bound clients get it through ``nextcloud_mcp_server.http``
  (``nextcloud_client_kwargs()`` and the ``nextcloud_httpx_client`` wrapper),
  which pass it to the ``nextcloud_client`` package as ``user_agent=``. That
  package cannot import this module (see ``tests/unit/test_client_import_boundary.py``).
- Clients for other services (Qdrant, the embedding gateway, document
  processors, ...) are built with ``service_httpx_client``.

The module imports nothing from the server, so it is cheap to import anywhere.
"""

from importlib.metadata import version
from typing import Any

import httpx2

__version__ = version("nextcloud-mcp-server")

APP_NAME = "Nextcloud MCP Server"

USER_AGENT = f"{APP_NAME}/{__version__}"

# Name of the app passwords Login Flow v2 creates: Nextcloud names them after
# the User-Agent of the flow's initiating request and lists them under
# "Devices & sessions". Without a version, so every login reads the same.
APP_PASSWORD_NAME = APP_NAME


def service_httpx_client(**kwargs: Any) -> httpx2.AsyncClient:
    """Create an ``httpx2.AsyncClient`` for a non-Nextcloud service.

    The client sends ``User-Agent: USER_AGENT`` as a client default. A
    ``User-Agent`` in the caller's ``headers``, or on a single request, wins.

    Nextcloud-bound clients use ``nextcloud_mcp_server.http.nextcloud_httpx_client``
    instead, which also sends Nextcloud's default headers.

    Args:
        **kwargs: Forwarded to ``httpx2.AsyncClient()``.
    """
    headers = httpx2.Headers({"User-Agent": USER_AGENT})
    headers.update(kwargs.get("headers") or {})
    kwargs["headers"] = headers
    return httpx2.AsyncClient(**kwargs)
