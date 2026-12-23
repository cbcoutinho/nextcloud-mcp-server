"""Fixtures shared by the end-to-end tests under ``tests/server``."""

import uuid

import pytest


@pytest.fixture
async def uploaded(nc_client, request):
    """Upload bytes as ``<UPLOAD_PREFIX><uuid><suffix>``; delete them afterwards.

    A test module sets ``UPLOAD_PREFIX`` to tell its files apart.
    """
    prefix = getattr(request.module, "UPLOAD_PREFIX", "mcp_upload_")
    created: list[str] = []

    async def _upload(body: bytes, suffix: str, content_type: str) -> str:
        path = f"{prefix}{uuid.uuid4().hex[:8]}{suffix}"
        await nc_client.webdav.write_file(path, body, content_type)
        created.append(path)
        return path

    yield _upload

    for path in created:
        try:
            await nc_client.webdav.delete_resource(path)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass
