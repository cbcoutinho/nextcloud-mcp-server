"""The buffered response's DEBUG size line is only built when DEBUG is on.

Building it reads ``response.content`` on every request otherwise, which the
groups and sharing client tests (plain ``Mock`` responses) caught.
"""

from __future__ import annotations

import logging
from unittest.mock import Mock, PropertyMock, patch

import pytest
from nextcloud_client import base
from nextcloud_client.base import BaseNextcloudClient

pytestmark = pytest.mark.unit


async def _no_read(*_args, **_kwargs):
    return None


@pytest.mark.anyio
async def test_content_not_touched_when_debug_is_off(caplog):
    response = Mock(status_code=200)
    content = PropertyMock(side_effect=AssertionError("content read"))
    type(response).content = content
    caplog.set_level(logging.INFO, logger=base.logger.name)
    with patch.object(base, "_read_bounded", _no_read):
        await BaseNextcloudClient._read_response_body(response, "GET", "/x", None)
    content.assert_not_called()


@pytest.mark.anyio
async def test_size_logged_without_body_when_debug_is_on(caplog):
    response = Mock(status_code=207, content=b"<d:href>Invented.pdf</d:href>")
    caplog.set_level(logging.DEBUG, logger=base.logger.name)
    with patch.object(base, "_read_bounded", _no_read):
        await BaseNextcloudClient._read_response_body(response, "GET", "/x", None)
    messages = [r.getMessage() for r in caplog.records]
    assert "Response [207] body_bytes=29" in messages
    assert not any("Invented" in m for m in messages)
