"""``POST /internal/vector-store/failed-documents/clear`` on the compose ``mcp``
service (Deck #2826): the route is mounted with the invented compose token,
refuses a missing or wrong bearer, validates its body and answers a dry run.

Only dry runs are sent: the compose store is shared with the other integration
tests, so a real clear could change what they see. The real clear is covered on
a strict-mode Qdrant server in ``test_dead_letter_redrive_qdrant_server.py``.
"""

import os

import httpx2
import pytest

pytestmark = pytest.mark.integration

_URL = "http://localhost:8000/internal/vector-store/failed-documents/clear"
# The compose ``mcp`` service's default VECTOR_STORE_FAILURES_TOKEN.
_TOKEN = os.environ.get("VECTOR_STORE_FAILURES_TOKEN") or "dev-webhook-secret-change-me"
_AUTH = {"Authorization": f"Bearer {_TOKEN}"}


async def test_dry_run_reports_counts_and_clears_nothing():
    async with httpx2.AsyncClient(timeout=30.0) as http:
        response = await http.post(_URL, headers=_AUTH, json={})
        narrowed = await http.post(
            _URL, headers=_AUTH, json={"dry_run": True, "reasons": ["timeout"]}
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"dry_run", "complete", "matched", "cleared", "by_reason"}
    assert body["dry_run"] is True
    assert body["complete"] is True
    assert isinstance(body["matched"], int)
    assert body["cleared"] == 0
    assert isinstance(body["by_reason"], dict)
    for counts in body["by_reason"].values():
        assert counts["matched"] > 0
        assert counts["cleared"] == 0
    assert body["matched"] == sum(c["matched"] for c in body["by_reason"].values())

    assert narrowed.status_code == 200, narrowed.text
    assert set(narrowed.json()["by_reason"]) <= {"timeout"}


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer not-the-failures-token"}],
    ids=["no-bearer", "wrong-bearer"],
)
async def test_missing_or_wrong_bearer_is_unauthorized(headers):
    async with httpx2.AsyncClient(timeout=30.0) as http:
        response = await http.post(_URL, headers=headers, json={"dry_run": True})
    assert response.status_code == 401
    assert response.content == b""


@pytest.mark.parametrize(
    "body",
    [{"surprise": 1}, {"reasons": []}, {"dry_run": "no"}, ["dry_run"]],
    ids=["unknown-key", "empty-reasons", "non-boolean-dry-run", "not-an-object"],
)
async def test_invalid_body_is_a_bad_request(body):
    async with httpx2.AsyncClient(timeout=30.0) as http:
        response = await http.post(_URL, headers=_AUTH, json=body)
    assert response.status_code == 400, response.text
    assert "error" in response.json()
