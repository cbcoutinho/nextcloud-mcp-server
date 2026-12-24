"""Drive ``_make_request`` from a mocked ``AsyncClient.request``.

``BaseNextcloudClient._make_request`` sends with ``build_request`` plus
``send(..., stream=True)`` and reads the body itself under a size limit. Tests
that pin the request a client sends (method, URL, headers, body) and how it
parses the answer were written against ``AsyncClient.request(method, url,
**kwargs)`` and a ``Mock`` response. :func:`route_send_to_request` keeps those
tests as they are: ``send`` calls whatever ``http.request`` is at that moment,
with the same arguments ``_make_request`` used to pass it.

A ``Mock`` response gets an empty streamed body, so the bounded read passes
through and the response's configured ``.json``, ``.text`` and ``.content``
stay as the test set them. The read itself is tested with real responses in
``tests/unit/client/test_buffered_response_limit.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, Mock

from httpx2 import Response


@dataclass
class _PendingRequest:
    method: str
    url: Any
    kwargs: dict[str, Any] = field(default_factory=dict)


async def _empty_body() -> AsyncIterator[bytes]:
    for chunk in ():
        yield chunk


def _streamable(response: Any) -> Any:
    """Give a ``Mock`` response the surface the bounded read uses."""
    if isinstance(response, Response):
        return response
    if not isinstance(getattr(response, "headers", None), dict):
        response.headers = {}
    response.aiter_bytes = Mock(side_effect=lambda *a, **k: _empty_body())
    response.aclose = AsyncMock()
    return response


def route_send_to_request(http: Mock) -> Mock:
    """Make ``http.build_request``/``http.send`` delegate to ``http.request``.

    Returns ``http``. The ``extensions`` ``_make_request`` adds (the streaming
    marker for the logging hook) are dropped, so ``request.call_args`` matches
    what it was before the bounded read.
    """

    def build_request(method: str, url: Any, **kwargs: Any) -> _PendingRequest:
        kwargs.pop("extensions", None)
        return _PendingRequest(method, url, kwargs)

    async def send(pending: _PendingRequest, **_: Any) -> Any:
        response = await http.request(pending.method, pending.url, **pending.kwargs)
        return _streamable(response)

    http.build_request = Mock(side_effect=build_request)
    http.send = AsyncMock(side_effect=send)
    return http


def request_mock_client() -> AsyncMock:
    """A bare ``AsyncMock`` http client routed through :func:`route_send_to_request`."""
    return route_send_to_request(AsyncMock())
