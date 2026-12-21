"""Unit tests for vector-sync error formatting (card 309)."""

import httpx2
import pytest

from nextcloud_mcp_server.vector._errors import format_exception_group


@pytest.mark.unit
def test_format_plain_exception_returns_its_class():
    # The class only: a message can hold a URL or a file name (Deck card #2362).
    exc = httpx2.ConnectError("Connection error /Invented Folder/x.pdf")
    assert format_exception_group(exc) == "ConnectError"


@pytest.mark.unit
def test_format_exception_group_names_leaf_cause():
    """A single-child group must surface the real ConnectError, not the group's
    useless 'unhandled errors in a TaskGroup' default message."""
    leaf = httpx2.ConnectError("Connection error")
    group = BaseExceptionGroup("unhandled errors in a TaskGroup", [leaf])

    formatted = format_exception_group(group)

    assert "ConnectError" in formatted
    assert "unhandled errors in a TaskGroup" not in formatted
    assert "1 sub-exception" in formatted


@pytest.mark.unit
def test_format_nested_exception_group_flattens_all_leaves():
    inner = BaseExceptionGroup(
        "inner", [ValueError("bad value"), httpx2.ConnectError("conn")]
    )
    outer = BaseExceptionGroup("outer", [inner, RuntimeError("boom")])

    formatted = format_exception_group(outer)

    assert "ValueError" in formatted
    assert "ConnectError" in formatted
    assert "RuntimeError" in formatted
    assert "3 sub-exceptions" in formatted


class TestEndpointContext:
    """GH #1345: an httpx2 timeout reprs as `ReadTimeout('')` and names nothing.

    An operator reading that line could not tell whether the embedding endpoint,
    Nextcloud or Qdrant had timed out.
    """

    def _request(self, url="https://ollama.example:11434/api/embed"):
        return httpx2.Request("POST", url)

    @pytest.mark.unit
    def test_timeout_names_the_endpoint(self):
        exc = httpx2.ReadTimeout("", request=self._request())

        formatted = format_exception_group(exc)

        assert "ReadTimeout" in formatted
        assert "POST ollama.example:11434/api/embed" in formatted

    @pytest.mark.unit
    def test_endpoint_survives_the_group_flattening(self):
        # The real #1345 shape: the embed runs in an anyio task group, so the
        # timeout reaches the log wrapped in a BaseExceptionGroup.
        leaf = httpx2.ReadTimeout("", request=self._request())
        group = BaseExceptionGroup("unhandled errors in a TaskGroup", [leaf])

        assert "/api/embed" in format_exception_group(group)

    @pytest.mark.unit
    def test_credentials_are_never_logged(self):
        # str(httpx2.URL) renders inline userinfo in the clear (only repr
        # obfuscates it), and a query string can carry a token — so the URL is
        # rebuilt from safe components rather than stringified.
        exc = httpx2.ReadTimeout(
            "",
            request=self._request("https://user:sekrit@ollama:11434/api/embed?tok=xyz"),
        )

        formatted = format_exception_group(exc)

        assert "sekrit" not in formatted
        assert "user" not in formatted
        assert "xyz" not in formatted
        assert "POST ollama:11434/api/embed" in formatted

    @pytest.mark.unit
    def test_status_error_reports_the_code(self):
        request = self._request()
        exc = httpx2.HTTPStatusError(
            "server error",
            request=request,
            response=httpx2.Response(503, request=request),
        )

        formatted = format_exception_group(exc)

        assert "HTTP 503" in formatted
        assert "/api/embed" in formatted

    @pytest.mark.unit
    def test_request_unset_degrades_to_the_class(self):
        # httpx2.RequestError.request RAISES RuntimeError when unset rather than
        # returning None, so a naive getattr would propagate out of a logging
        # helper and lose the log line entirely.
        exc = httpx2.ReadTimeout("")

        assert format_exception_group(exc) == "ReadTimeout"

    @pytest.mark.unit
    def test_non_httpx_exception_is_unchanged(self):
        exc = ValueError("bad value for Invented.pdf")

        assert format_exception_group(exc) == "ValueError"


@pytest.mark.unit
def test_webdav_endpoint_is_templated():
    request = httpx2.Request(
        "GET", "https://cloud.example.test/remote.php/dav/files/u7/Invented/a.pdf"
    )
    exc = httpx2.HTTPStatusError(
        "Client error for url .../Invented/a.pdf",
        request=request,
        response=httpx2.Response(404, request=request),
    )

    formatted = format_exception_group(exc)

    assert formatted == (
        "HTTPStatusError on GET cloud.example.test"
        "/remote.php/dav/files/{user}/{path} (HTTP 404)"
    )
