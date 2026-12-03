"""Uploading and downloading note attachments through the Notes API (v1.4).

``POST /apps/notes/api/v1.4/attachment/{id}``, multipart field ``file``,
answering ``{"filename": ".attachments.<id>/name"}`` (Notes 6.1). See
nextcloud/notes ``docs/api/v1.md``, "Put attachment".
"""

import httpx2
import pytest
from httpx2 import AsyncClient, HTTPStatusError
from nextcloud_client.notes import NotesClient, attachment_markdown
from nextcloud_client.webdav import OversizeDownload

pytestmark = pytest.mark.unit


def _response(status: int, json: object) -> httpx2.Response:
    request = httpx2.Request("POST", "https://nc.example/index.php/apps/notes")
    return httpx2.Response(status, json=json, request=request)


def _client(mocker, response: httpx2.Response):
    http = mocker.AsyncMock(spec=AsyncClient)
    http.request.return_value = response
    return NotesClient(http, "alice"), http


class TestUploadAttachment:
    async def test_posts_multipart_and_returns_stored_path(self, mocker):
        client, http = _client(
            mocker, _response(200, {"filename": ".attachments.7/board.png"})
        )

        stored = await client.upload_attachment(7, "board.png", b"\x89PNG")

        assert stored == ".attachments.7/board.png"
        method, url = http.request.call_args.args
        # Bare /apps path: _make_request adds /index.php.
        assert (method, url) == (
            "POST",
            "/index.php/apps/notes/api/v1.4/attachment/7",
        )
        files = http.request.call_args.kwargs["files"]
        assert files == {"file": ("board.png", b"\x89PNG", "image/png")}

    async def test_explicit_mime_type_wins(self, mocker):
        client, http = _client(mocker, _response(200, {"filename": "x"}))

        await client.upload_attachment(7, "scan", b"%PDF", "application/pdf")

        assert http.request.call_args.kwargs["files"]["file"][2] == "application/pdf"

    async def test_unknown_type_falls_back_to_octet_stream(self, mocker):
        client, http = _client(mocker, _response(200, {"filename": "x"}))

        await client.upload_attachment(7, "blob", b"\x00")

        assert (
            http.request.call_args.kwargs["files"]["file"][2]
            == "application/octet-stream"
        )

    @pytest.mark.parametrize("payload", [[], {}, {"filename": ""}, {"filename": 3}])
    async def test_response_without_filename_raises(self, mocker, payload):
        """notes_api#fail answers ``[]``; never hand back a bogus path."""
        client, _ = _client(mocker, _response(200, payload))

        with pytest.raises(ValueError, match="without a filename"):
            await client.upload_attachment(7, "board.png", b"x")

    async def test_old_notes_405_propagates(self, mocker):
        client, _ = _client(mocker, _response(405, {}))

        with pytest.raises(HTTPStatusError) as exc:
            await client.upload_attachment(7, "board.png", b"x")

        assert exc.value.response.status_code == 405


class TestAttachmentMarkdown:
    def test_plain_name(self):
        assert (
            attachment_markdown("board.png", ".attachments.7/board.png")
            == "![board.png](.attachments.7/board.png)"
        )

    def test_segments_are_encoded_like_encode_uri_component(self):
        """Spaces and brackets would end the link; the slash between segments stays."""
        assert (
            attachment_markdown("my board (1).png", ".attachments.7/my board (1).png")
            == "![my board (1).png](.attachments.7/my%20board%20(1).png)"
        )

    def test_reserved_characters_are_escaped(self):
        assert attachment_markdown("a", "a#b?c&d.png") == "![a](a%23b%3Fc%26d.png)"


class TestGetAttachment:
    """``GET /apps/notes/api/v1.4/attachment/{id}?path=...``: Notes resolves the
    path against the note's category folder, so the client sends it as given."""

    def _client(self, response: httpx2.Response):
        requests: list[httpx2.Request] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            return response

        http = AsyncClient(
            transport=httpx2.MockTransport(handler), base_url="https://nc.example"
        )
        return NotesClient(http, "alice"), requests

    async def test_downloads_through_the_notes_api(self):
        client, requests = self._client(
            httpx2.Response(
                200,
                content=b"\x89PNG\xff",
                headers={"content-type": "Image/PNG; charset=binary"},
            )
        )

        content, mime = await client.get_attachment(7, ".attachments.7/a b.png")

        assert (content, mime) == (b"\x89PNG\xff", "image/png")
        (request,) = requests
        assert request.method == "GET"
        assert request.url.path == "/index.php/apps/notes/api/v1.4/attachment/7"
        assert dict(request.url.params) == {"path": ".attachments.7/a b.png"}

    async def test_missing_content_type_is_octet_stream(self):
        client, _ = self._client(httpx2.Response(200, content=b"x"))

        _, mime = await client.get_attachment(7, "x")

        assert mime == "application/octet-stream"

    async def test_404_propagates(self):
        client, _ = self._client(httpx2.Response(404))

        with pytest.raises(HTTPStatusError):
            await client.get_attachment(7, "gone.png")

    async def test_max_bytes_caps_the_download(self):
        client, _ = self._client(httpx2.Response(200, content=b"x" * 11))

        with pytest.raises(OversizeDownload, match="11 bytes"):
            await client.get_attachment(7, "a.bin", max_bytes=10)

    async def test_max_bytes_can_depend_on_the_mime_type(self):
        client, _ = self._client(
            httpx2.Response(
                200, content=b"x" * 11, headers={"content-type": "image/png"}
            )
        )
        limits = {"image/png": 11, "application/pdf": 10}

        content, _ = await client.get_attachment(7, "a", max_bytes=limits.__getitem__)

        assert len(content) == 11
