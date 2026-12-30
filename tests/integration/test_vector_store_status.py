"""``GET /internal/vector-store/status`` on the compose ``mcp`` service
(Deck #2699): default Qdrant settings, the invented compose token."""

import os

import anyio
import httpx2
import pytest

pytestmark = pytest.mark.integration

_URL = "http://localhost:8000/internal/vector-store/status"
# The compose ``mcp`` service's default VECTOR_STORE_STATUS_TOKEN.
_TOKEN = os.environ.get("VECTOR_STORE_STATUS_TOKEN") or "dev-webhook-secret-change-me"


async def test_status_reports_an_opened_qdrant_store():
    headers = {"Authorization": f"Bearer {_TOKEN}"}
    body: dict = {}
    async with httpx2.AsyncClient(timeout=10.0) as http:
        # The store opens with vector sync's startup; wait for it briefly.
        for _ in range(30):
            response = await http.get(_URL, headers=headers)
            assert response.status_code == 200, response.text
            body = response.json()
            if body["read"] == "ok":
                break
            await anyio.sleep(2)
        unauthorised = await http.get(_URL)

    assert body["backend"] == "qdrant"
    assert body["read"] == "ok", body
    assert body["error"] is None
    assert isinstance(body["elapsed_ms"], int)
    assert unauthorised.status_code == 401
