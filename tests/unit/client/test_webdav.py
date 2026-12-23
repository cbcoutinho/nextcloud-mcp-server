"""Unit tests for WebDAV client."""

import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, Mock
from urllib.parse import quote, unquote
from xml.sax.saxutils import escape as xml_escape

import httpx2
import pytest
from httpx2 import HTTPStatusError
from hypothesis import example, given
from hypothesis import strategies as st
from nextcloud_client.http import nextcloud_httpx_client
from nextcloud_client.webdav import (
    WebDAVClient,
    _range_total,
    like_predicate,
    normalize_etag,
)

from tests._request_mock import request_mock_client


@pytest.mark.unit
async def test_find_by_tag_calls_search_files(mocker):
    """Test that find_by_tag constructs correct search query."""
    # Create mock HTTP client
    mock_http_client = request_mock_client()

    # Create WebDAVClient instance
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock the search_files method to avoid actual HTTP calls
    mock_search_files = mocker.patch.object(client, "search_files", return_value=[])

    # Call find_by_tag
    await client.find_by_tag("vector-index")

    # Verify search_files was called with correct parameters
    mock_search_files.assert_called_once()
    call_args = mock_search_files.call_args

    # Check that the where_conditions contains the tag name
    assert "vector-index" in call_args.kwargs["where_conditions"]
    assert "<oc:tags/>" in call_args.kwargs["where_conditions"]
    assert "<d:like>" in call_args.kwargs["where_conditions"]

    # Check that tags property is requested
    assert "tags" in call_args.kwargs["properties"]


@pytest.mark.unit
async def test_find_by_tag_with_scope_and_limit(mocker):
    """Test find_by_tag passes scope and limit parameters."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    mock_search_files = mocker.patch.object(client, "search_files", return_value=[])

    # Call with scope and limit
    await client.find_by_tag("test-tag", scope="Documents", limit=10)

    # Verify parameters were passed through
    call_args = mock_search_files.call_args
    assert call_args.kwargs["scope"] == "Documents"
    assert call_args.kwargs["limit"] == 10


@pytest.mark.unit
def test_parse_search_response_with_tags(mocker):
    """Test that _parse_search_response correctly parses tags."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock XML response with tags (comma-separated format)
    xml_content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/Documents/test.pdf</d:href>
            <d:propstat>
                <d:prop>
                    <d:displayname>test.pdf</d:displayname>
                    <d:getcontenttype>application/pdf</d:getcontenttype>
                    <d:getcontentlength>1024</d:getcontentlength>
                    <d:getetag>"abc123"</d:getetag>
                    <oc:fileid>12345</oc:fileid>
                    <oc:tags>vector-index,important</oc:tags>
                    <d:resourcetype/>
                </d:prop>
            </d:propstat>
        </d:response>
    </d:multistatus>"""

    # Parse the response
    results = client._parse_search_response(xml_content, scope="Documents")

    # Verify tags were parsed correctly
    assert len(results) == 1
    assert "tags" in results[0]
    assert results[0]["tags"] == ["vector-index", "important"]
    assert results[0]["name"] == "test.pdf"
    assert results[0]["content_type"] == "application/pdf"


@pytest.mark.unit
def test_parse_search_response_with_empty_tags(mocker):
    """Test that _parse_search_response handles files without tags."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock XML response without tags
    xml_content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/Documents/test.txt</d:href>
            <d:propstat>
                <d:prop>
                    <d:displayname>test.txt</d:displayname>
                    <d:getcontenttype>text/plain</d:getcontenttype>
                    <oc:tags/>
                    <d:resourcetype/>
                </d:prop>
            </d:propstat>
        </d:response>
    </d:multistatus>"""

    # Parse the response
    results = client._parse_search_response(xml_content, scope="Documents")

    # Verify tags field is empty list
    assert len(results) == 1
    assert "tags" in results[0]
    assert results[0]["tags"] == []


@pytest.mark.unit
async def test_get_file_info_returns_file_details(mocker):
    """Test that get_file_info returns file info including file ID."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock PROPFIND response
    mock_response = AsyncMock()
    mock_response.status_code = 207
    mock_response.content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/Documents/test.pdf</d:href>
            <d:propstat>
                <d:prop>
                    <oc:fileid>12345</oc:fileid>
                    <d:displayname>test.pdf</d:displayname>
                    <d:getcontentlength>1024</d:getcontentlength>
                    <d:getcontenttype>application/pdf</d:getcontenttype>
                    <d:getlastmodified>Sat, 01 Jan 2025 00:00:00 GMT</d:getlastmodified>
                    <d:getetag>"abc123"</d:getetag>
                    <d:resourcetype/>
                </d:prop>
            </d:propstat>
        </d:response>
    </d:multistatus>"""
    mock_response.raise_for_status = mocker.Mock()

    mock_http_client.request = AsyncMock(return_value=mock_response)

    # Call get_file_info
    result = await client.get_file_info("Documents/test.pdf")

    # Verify result
    assert result is not None
    assert result["id"] == 12345
    assert result["name"] == "test.pdf"
    assert result["path"] == "Documents/test.pdf"
    assert result["content_type"] == "application/pdf"
    assert result["size"] == 1024
    assert result["etag"] == "abc123"
    assert result["is_directory"] is False


@pytest.mark.unit
async def test_get_file_info_raises_on_404(mocker):
    """get_file_info now raises HTTPStatusError on 404 (was: returned None).

    The contract was widened so verify-on-read can distinguish a definitive
    404 from an ambiguous malformed-PROPFIND response. Callers that want
    "absent → None" semantics should catch HTTPStatusError and check the
    status code themselves.
    """
    from httpx2 import HTTPStatusError, Response

    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock 404 response
    mock_response = mocker.Mock(spec=Response)
    mock_response.status_code = 404
    mock_http_client.request = AsyncMock(
        side_effect=HTTPStatusError(
            "Not Found", request=mocker.Mock(), response=mock_response
        )
    )

    with pytest.raises(HTTPStatusError) as exc_info:
        await client.get_file_info("nonexistent.pdf")

    assert exc_info.value.response.status_code == 404


@pytest.mark.unit
async def test_create_tag_creates_system_tag(mocker):
    """Test that create_tag creates a system tag via WebDAV."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock WebDAV response with Content-Location header
    mock_response = AsyncMock()
    mock_response.status_code = 201
    mock_response.headers = {"Content-Location": "/remote.php/dav/systemtags/42"}
    mock_response.raise_for_status = mocker.Mock()

    mock_http_client.post = AsyncMock(return_value=mock_response)

    # Call create_tag
    result = await client.create_tag("vector-index")

    # Verify result
    assert result["id"] == 42
    assert result["name"] == "vector-index"
    assert result["userVisible"] is True
    assert result["userAssignable"] is True

    # Verify API call
    mock_http_client.post.assert_called_once()
    call_args = mock_http_client.post.call_args
    assert call_args[0][0] == "/remote.php/dav/systemtags/"
    assert call_args[1]["json"]["name"] == "vector-index"
    assert call_args[1]["json"]["userVisible"] is True
    assert call_args[1]["json"]["userAssignable"] is True


@pytest.mark.unit
async def test_get_or_create_tag_returns_existing_tag(mocker):
    """Test that get_or_create_tag returns existing tag without creating."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock existing tag
    mocker.patch.object(
        client,
        "get_tag_by_name",
        return_value={"id": 42, "name": "vector-index", "userVisible": True},
    )
    mock_create = mocker.patch.object(client, "create_tag")

    # Call get_or_create_tag
    result = await client.get_or_create_tag("vector-index")

    # Verify existing tag returned without creating
    assert result["id"] == 42
    mock_create.assert_not_called()


@pytest.mark.unit
async def test_get_or_create_tag_creates_new_tag(mocker):
    """Test that get_or_create_tag creates tag when not found."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock no existing tag
    mocker.patch.object(client, "get_tag_by_name", return_value=None)
    mock_create_tag = mocker.patch.object(
        client,
        "create_tag",
        return_value={"id": 42, "name": "vector-index", "userVisible": True},
    )

    # Call get_or_create_tag
    result = await client.get_or_create_tag("vector-index")

    # Verify tag was created
    assert result["id"] == 42
    mock_create_tag.assert_called_once_with("vector-index", True, True)


@pytest.mark.unit
async def test_assign_tag_to_file_success(mocker):
    """Test that assign_tag_to_file assigns tag via WebDAV."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock 201 Created response
    mock_response = AsyncMock()
    mock_response.status_code = 201

    mock_http_client.request = AsyncMock(return_value=mock_response)

    # Call assign_tag_to_file
    result = await client.assign_tag_to_file(12345, 42)

    # Verify result
    assert result is True

    # Verify API call
    mock_http_client.request.assert_called_once()
    call_args = mock_http_client.request.call_args
    assert call_args[0][0] == "PUT"
    assert "/systemtags-relations/files/12345/42" in call_args[0][1]


@pytest.mark.unit
async def test_assign_tag_to_file_already_assigned(mocker):
    """Test that assign_tag_to_file handles already assigned (409) gracefully."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock 409 Conflict response (already assigned)
    mock_response = AsyncMock()
    mock_response.status_code = 409

    mock_http_client.request = AsyncMock(return_value=mock_response)

    # Call assign_tag_to_file
    result = await client.assign_tag_to_file(12345, 42)

    # Verify result (should succeed even with 409)
    assert result is True


@pytest.mark.unit
async def test_remove_tag_from_file_success(mocker):
    """Test that remove_tag_from_file removes tag via WebDAV."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock 204 No Content response
    mock_response = AsyncMock()
    mock_response.status_code = 204

    mock_http_client.request = AsyncMock(return_value=mock_response)

    # Call remove_tag_from_file
    result = await client.remove_tag_from_file(12345, 42)

    # Verify result
    assert result is True

    # Verify API call
    mock_http_client.request.assert_called_once()
    call_args = mock_http_client.request.call_args
    assert call_args[0][0] == "DELETE"
    assert "/systemtags-relations/files/12345/42" in call_args[0][1]


@pytest.mark.unit
async def test_remove_tag_from_file_not_assigned(mocker):
    """Test that remove_tag_from_file handles not assigned (404) gracefully."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Mock 404 Not Found response (tag wasn't assigned)
    mock_response = AsyncMock()
    mock_response.status_code = 404

    mock_http_client.request = AsyncMock(return_value=mock_response)

    # Call remove_tag_from_file
    result = await client.remove_tag_from_file(12345, 42)

    # Verify result (should succeed even with 404)
    assert result is True


@pytest.mark.unit
async def test_get_files_by_tag_detects_directories(mocker):
    """get_files_by_tag must flag tagged folders via <d:resourcetype/>.

    Tagged folders need ``is_directory=True`` so the tag-exclusion layer
    (issue #710) can hide their descendants.
    """
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # Two-entry response: one regular file, one collection (folder).
    xml_content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/Secret.txt</d:href>
            <d:propstat>
                <d:prop>
                    <oc:fileid>101</oc:fileid>
                    <d:displayname>Secret.txt</d:displayname>
                    <d:getcontentlength>42</d:getcontentlength>
                    <d:getcontenttype>text/plain</d:getcontenttype>
                    <d:getlastmodified>Wed, 01 Jan 2025 00:00:00 GMT</d:getlastmodified>
                    <d:getetag>"abc"</d:getetag>
                    <d:resourcetype/>
                </d:prop>
            </d:propstat>
        </d:response>
        <d:response>
            <d:href>/remote.php/dav/files/testuser/Private/</d:href>
            <d:propstat>
                <d:prop>
                    <oc:fileid>102</oc:fileid>
                    <d:displayname>Private</d:displayname>
                    <d:getlastmodified>Wed, 01 Jan 2025 00:00:00 GMT</d:getlastmodified>
                    <d:getetag>"def"</d:getetag>
                    <d:resourcetype><d:collection/></d:resourcetype>
                </d:prop>
            </d:propstat>
        </d:response>
    </d:multistatus>"""

    mock_response = AsyncMock()
    mock_response.content = xml_content
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    files = await client.get_files_by_tag(42)

    assert len(files) == 2
    by_path = {f["path"]: f for f in files}

    assert by_path["/Secret.txt"]["is_directory"] is False
    assert by_path["/Private/"]["is_directory"] is True

    # Sanity-check the REPORT body asks for resourcetype.
    call_args = mock_http_client.request.call_args
    assert "<d:resourcetype/>" in call_args.kwargs["content"]
    assert "<oc:systemtag>42</oc:systemtag>" in call_args.kwargs["content"]


@pytest.mark.unit
async def test_list_directory_decodes_non_ascii_names(mocker):
    """list_directory must percent-decode <d:href> for non-ASCII filenames (issue #776).

    RFC 3986 requires <d:href> to be percent-encoded, so a Chinese-named directory
    arrives as e.g. "%e5%ad%a6%e7%94%9f%e9%82%ae%e7%ae%b1". The MCP response should
    expose the decoded "学生邮箱", not the encoded form.
    """
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    # PROPFIND response with one Chinese-named subdirectory and one ASCII file.
    # The first <d:response> is the parent directory and is skipped by list_directory.
    xml_content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/</d:href>
            <d:propstat>
                <d:prop>
                    <d:resourcetype><d:collection/></d:resourcetype>
                </d:prop>
            </d:propstat>
        </d:response>
        <d:response>
            <d:href>/remote.php/dav/files/testuser/%e5%ad%a6%e7%94%9f%e9%82%ae%e7%ae%b1/</d:href>
            <d:propstat>
                <d:prop>
                    <d:displayname>\xe5\xad\xa6\xe7\x94\x9f\xe9\x82\xae\xe7\xae\xb1</d:displayname>
                    <d:resourcetype><d:collection/></d:resourcetype>
                </d:prop>
            </d:propstat>
        </d:response>
        <d:response>
            <d:href>/remote.php/dav/files/testuser/notes.txt</d:href>
            <d:propstat>
                <d:prop>
                    <d:displayname>notes.txt</d:displayname>
                    <d:getcontentlength>10</d:getcontentlength>
                    <d:getcontenttype>text/plain</d:getcontenttype>
                    <d:resourcetype/>
                </d:prop>
            </d:propstat>
        </d:response>
    </d:multistatus>"""

    mock_response = AsyncMock()
    mock_response.content = xml_content
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    items = await client.list_directory("")

    by_name = {item["name"]: item for item in items}
    assert "学生邮箱" in by_name, f"expected decoded Chinese name, got: {list(by_name)}"
    assert by_name["学生邮箱"]["is_directory"] is True
    assert by_name["学生邮箱"]["path"] == "学生邮箱"

    # ASCII entries must keep working.
    assert "notes.txt" in by_name
    assert by_name["notes.txt"]["is_directory"] is False


@pytest.mark.unit
async def test_list_directory_requests_and_parses_etag(mocker):
    """list_directory must request <d:getetag/> and expose each file's etag
    (quotes stripped) so a caller can obtain one for write_file's if_match
    without a full read -- parity with the search/find paths."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    xml_content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/</d:href>
            <d:propstat>
                <d:prop>
                    <d:resourcetype><d:collection/></d:resourcetype>
                </d:prop>
            </d:propstat>
        </d:response>
        <d:response>
            <d:href>/remote.php/dav/files/testuser/notes.txt</d:href>
            <d:propstat>
                <d:prop>
                    <d:displayname>notes.txt</d:displayname>
                    <d:getcontentlength>10</d:getcontentlength>
                    <d:getcontenttype>text/plain</d:getcontenttype>
                    <d:getetag>"abc123"</d:getetag>
                    <d:resourcetype/>
                </d:prop>
            </d:propstat>
        </d:response>
    </d:multistatus>"""

    mock_response = AsyncMock()
    mock_response.content = xml_content
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    items = await client.list_directory("")

    # The PROPFIND body must ask for the etag.
    sent_body = mock_http_client.request.call_args.kwargs["content"]
    assert "getetag" in sent_body

    by_name = {item["name"]: item for item in items}
    assert by_name["notes.txt"]["etag"] == "abc123"


@pytest.mark.unit
def test_parse_search_response_decodes_non_ascii_paths(mocker):
    """_parse_search_response must percent-decode <d:href> for non-ASCII paths (issue #776).

    Affects find_by_name, find_by_type, list_favorites, and search_files: the `path`
    and `href` fields would otherwise leak percent-encoded URL form to callers.
    """
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    xml_content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/%e5%ad%a6%e7%94%9f%e9%82%ae%e7%ae%b1/report.pdf</d:href>
            <d:propstat>
                <d:prop>
                    <d:displayname>report.pdf</d:displayname>
                    <d:getcontenttype>application/pdf</d:getcontenttype>
                    <d:getcontentlength>1024</d:getcontentlength>
                    <d:resourcetype/>
                </d:prop>
            </d:propstat>
        </d:response>
    </d:multistatus>"""

    results = client._parse_search_response(xml_content, scope="")

    assert len(results) == 1
    assert results[0]["path"] == "学生邮箱/report.pdf"
    assert results[0]["href"] == "/remote.php/dav/files/testuser/学生邮箱/report.pdf"
    # name comes from <d:displayname>, which is not URL-encoded; sanity-check it.
    assert results[0]["name"] == "report.pdf"


def _request_url(mock_http_client) -> str:
    """Positional URL passed to the underlying httpx2 ``request`` call."""
    return mock_http_client.request.call_args[0][1]


_DAV_ROOT = "/remote.php/dav/files/testuser/"
# A path segment: anything but a separator, and not the parent reference.
_segments = st.text(
    st.characters(blacklist_categories=("Cs",), blacklist_characters="/\\"),
    min_size=1,
).filter(lambda s: s != "..")


@pytest.mark.unit
@given(st.lists(_segments), st.booleans())
@example(["a", "b #1.pdf"], False)  # `#` would truncate the URL to a fragment
@example(["law", "x, y  z.pdf"], True)
@example(["学生邮箱", "r.pdf"], False)
@example(["..hidden.txt"], False)  # only a whole `..` segment escapes
@example(["a..b", "file...txt"], False)
@example([], True)
def test_webdav_path_encodes_the_decoded_path_exactly_once(segments, leading_slash):
    """Every caller-path builder routes through _webdav_path: the decoded path,
    leading slash stripped, encoded once under the user's DAV root."""
    path = ("/" if leading_slash else "") + "/".join(segments)

    built = WebDAVClient(AsyncMock(), "testuser")._webdav_path(path)

    assert built.startswith(_DAV_ROOT)
    encoded = built.removeprefix(_DAV_ROOT)
    assert not set(encoded) & set("#? ")
    assert unquote(encoded) == path.lstrip("/")


@pytest.mark.unit
@given(st.lists(_segments), st.integers(min_value=0), st.sampled_from("/\\"))
@example([], 0, "/")  # a bare ".."
@example(["Documents"], 1, "\\")  # Documents\..
def test_webdav_path_rejects_any_parent_segment(segments, position, separator):
    """'..' is normalised away by the URL layer before the request is sent, so
    it would address another user's home under the same DAV root. A backslash
    separates too: the URL layer folds it to '/'."""
    at = position % (len(segments) + 1)
    path = separator.join([*segments[:at], "..", *segments[at:]])

    with pytest.raises(ValueError, match=r"\.\."):
        WebDAVClient(AsyncMock(), "testuser")._webdav_path(path)


@pytest.mark.unit
@pytest.mark.parametrize("scope", ["../bob", "Documents/../../bob", "..\\bob", ".."])
async def test_search_files_rejects_parent_segment_in_scope(scope):
    """The SEARCH scope is spliced into <d:href>, bypassing _webdav_path, so it
    must be refused before any request is sent (GHSA-hm6h-w267-3m7j)."""
    http = request_mock_client()
    with pytest.raises(ValueError, match=r"\.\."):
        await WebDAVClient(http, "testuser").search_files(scope=scope)
    http.request.assert_not_called()


@pytest.mark.unit
async def test_read_file_encodes_special_chars(mocker):
    """read_file must percent-encode '#', commas, and spaces in the path (card 309).

    Paths arrive already URL-decoded from PROPFIND/REPORT, so an unencoded '#'
    reaches httpx2 as a URL fragment and silently truncates the request → 404 on
    valid files (e.g. OHR-Bench law filenames). The outgoing request path must be
    percent-encoded.
    """
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    client._principal_discovered = True

    mock_response = AsyncMock()
    mock_response.content = b"%PDF-1.4 data"
    mock_response.headers = {"content-type": "application/pdf"}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    # Name with a '#', a comma, a double space and a trailing space before ".pdf".
    await client.read_file("law/ADMA BioManufacturing, LLC -  Amendment #2 .pdf")

    url = _request_url(mock_http_client)
    assert url.startswith("/remote.php/dav/files/testuser/")
    # The hazardous characters are encoded; path separators are preserved.
    assert "%23" in url  # '#'
    assert "%2C" in url  # ','
    assert "%20" in url  # space
    assert "#" not in url
    assert ", " not in url
    assert "/law/" in url


@pytest.mark.unit
async def test_read_file_ascii_path_unchanged(mocker):
    """A plain ASCII path must pass through unchanged (no spurious encoding)."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    client._principal_discovered = True

    mock_response = AsyncMock()
    mock_response.content = b"data"
    mock_response.headers = {"content-type": "text/plain"}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    await client.read_file("Documents/notes.txt")

    assert (
        _request_url(mock_http_client)
        == "/remote.php/dav/files/testuser/Documents/notes.txt"
    )


@pytest.mark.unit
async def test_read_file_raises_on_truncated_body(mocker):
    """A body shorter than Content-Length is a poisoned/truncated download (#965).

    httpx2 can hand back empty/short bytes on a healthy-looking 200 when a pooled
    keep-alive connection is desynced. read_file must raise a retryable transport
    error (so the vector-sync processor retries/re-queues instead of parsing the
    empty bytes and dead-lettering the file), not return the truncated content.
    """
    from httpx2 import RemoteProtocolError

    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    mock_response = AsyncMock()
    mock_response.content = b""  # poisoned connection delivered nothing
    mock_response.headers = {
        "content-type": "application/pdf",
        "content-length": "187564",
    }
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    with pytest.raises(RemoteProtocolError, match="Truncated download"):
        await client.read_file("Active-Personal/fw9-filled.pdf")


@pytest.mark.unit
async def test_read_file_accepts_matching_content_length(mocker):
    """A body matching Content-Length is returned unchanged."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    body = b"%PDF-1.7 full body"
    mock_response = AsyncMock()
    mock_response.content = body
    mock_response.headers = {
        "content-type": "application/pdf",
        "content-length": str(len(body)),
    }
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    content, content_type, _ = await client.read_file("Documents/report.pdf")
    assert content == body
    assert content_type == "application/pdf"


@pytest.mark.unit
async def test_read_file_accepts_gzip_response_shorter_than_content_length(mocker):
    """A gzip response's Content-Length is the compressed wire size, not the
    decompressed body httpx2 hands back in ``response.content`` — comparing
    the two would misfire on every compressible file Nextcloud gzips (#1099).
    """
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    body = b'{"key": "value"} ' * 2000  # compressible enough to be gzipped
    mock_response = AsyncMock()
    mock_response.content = body  # httpx2 already decompressed this
    mock_response.headers = {
        "content-type": "application/json",
        "content-encoding": "gzip",
        "content-length": "128",  # compressed size on the wire, << len(body)
    }
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    content, _, _ = await client.read_file("Documents/index.json")
    assert content == body


@pytest.mark.unit
async def test_read_file_skips_check_without_content_length(mocker):
    """A header-less (e.g. chunked) response must not raise — nothing to compare."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    body = b"chunked body of unknown declared length"
    mock_response = AsyncMock()
    mock_response.content = body
    mock_response.headers = {"content-type": "text/plain"}  # no content-length
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    content, _, _ = await client.read_file("Documents/stream.txt")
    assert content == body


@pytest.mark.unit
async def test_read_file_returns_etag_stripped_of_quotes(mocker):
    """The ETag header is surfaced so callers can round-trip it into write_file's
    if_match and detect a concurrent edit instead of silently overwriting it."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    mock_response = AsyncMock()
    mock_response.content = b"hello"
    mock_response.headers = {"content-type": "text/plain", "etag": '"abc123"'}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    _, _, etag = await client.read_file("Documents/notes.txt")
    assert etag == "abc123"


@pytest.mark.unit
async def test_read_file_returns_none_etag_when_absent(mocker):
    """No ETag header (unlikely on Nextcloud, but not every WebDAV server sends
    one) must not raise -- callers simply can't pass if_match for this read."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    mock_response = AsyncMock()
    mock_response.content = b"hello"
    mock_response.headers = {"content-type": "text/plain"}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    _, _, etag = await client.read_file("Documents/notes.txt")
    assert etag is None


@pytest.mark.unit
async def test_write_file_sends_if_match_header_when_provided(mocker):
    """if_match must reach the server as a quoted If-Match header."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    client._principal_discovered = True

    mock_response = AsyncMock()
    mock_response.status_code = 204
    # A real dict: AsyncMock attribute access would make headers.get() return a
    # coroutine, which is not how httpx2 behaves.
    mock_response.headers = {"etag": '"new-etag"'}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    await client.write_file("Documents/notes.txt", b"new", if_match="abc123")

    headers = mock_http_client.request.call_args.kwargs["headers"]
    assert headers["If-Match"] == '"abc123"'


@pytest.mark.unit
async def test_write_file_sends_create_only_header_by_default(mocker):
    """Fail-closed default: with no if_match, a create-only ``If-None-Match: *``
    is sent so an existing file is never silently overwritten (no unconditional
    last-write-wins PUT anymore)."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    client._principal_discovered = True

    mock_response = AsyncMock()
    mock_response.status_code = 201
    mock_response.headers = {"etag": '"new-etag"'}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    await client.write_file("Documents/new.txt", b"new")

    headers = mock_http_client.request.call_args.kwargs["headers"]
    assert headers["If-None-Match"] == "*"
    assert "If-Match" not in headers


@pytest.mark.unit
async def test_write_file_sends_force_header_for_star(mocker):
    """if_match='*' is the explicit force-overwrite escape hatch: send a bare
    (unquoted) ``If-Match: *`` so the PUT overwrites an existing file but still
    fails if the file does not exist."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    client._principal_discovered = True

    mock_response = AsyncMock()
    mock_response.status_code = 204
    # A real dict: AsyncMock attribute access would make headers.get() return a
    # coroutine, which is not how httpx2 behaves.
    mock_response.headers = {"etag": '"new-etag"'}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    await client.write_file("Documents/notes.txt", b"new", if_match="*")

    headers = mock_http_client.request.call_args.kwargs["headers"]
    assert headers["If-Match"] == "*"
    assert "If-None-Match" not in headers


@pytest.mark.unit
async def test_write_file_returns_structured_result_on_stale_etag(mocker):
    """412 from an If-Match etag (the file changed since if_match was read) is a
    known conflict status: return a structured 'concurrent edit' dict, don't
    raise, matching move_resource/copy_resource's handling of their own
    conflict statuses."""
    from httpx2 import HTTPStatusError, Response

    client = WebDAVClient(AsyncMock(), "testuser")
    mocker.patch.object(client, "_ensure_principal_id", AsyncMock())
    resp412 = mocker.Mock(spec=Response)
    resp412.status_code = 412
    mocker.patch.object(
        client,
        "_make_request",
        AsyncMock(
            side_effect=HTTPStatusError("x", request=mocker.Mock(), response=resp412)
        ),
    )

    result = await client.write_file("Documents/notes.txt", b"new", if_match="stale")
    assert result["status_code"] == 412
    assert "modified" in result["message"]


@pytest.mark.unit
async def test_write_file_returns_already_exists_on_create_conflict(mocker):
    """412 from the create-only default (If-None-Match: *) means the path
    already exists -- surface a distinct, actionable 'read it first' message."""
    from httpx2 import HTTPStatusError, Response

    client = WebDAVClient(AsyncMock(), "testuser")
    mocker.patch.object(client, "_ensure_principal_id", AsyncMock())
    resp412 = mocker.Mock(spec=Response)
    resp412.status_code = 412
    mocker.patch.object(
        client,
        "_make_request",
        AsyncMock(
            side_effect=HTTPStatusError("x", request=mocker.Mock(), response=resp412)
        ),
    )

    result = await client.write_file("Documents/notes.txt", b"new")
    assert result["status_code"] == 412
    assert "already exists" in result["message"]


@pytest.mark.unit
async def test_write_file_returns_missing_on_force_overwrite_of_absent_file(mocker):
    """412 from a force-overwrite (If-Match: *) means the file does not exist --
    surface a distinct message rather than the generic conflict text."""
    from httpx2 import HTTPStatusError, Response

    client = WebDAVClient(AsyncMock(), "testuser")
    mocker.patch.object(client, "_ensure_principal_id", AsyncMock())
    resp412 = mocker.Mock(spec=Response)
    resp412.status_code = 412
    mocker.patch.object(
        client,
        "_make_request",
        AsyncMock(
            side_effect=HTTPStatusError("x", request=mocker.Mock(), response=resp412)
        ),
    )

    result = await client.write_file("Documents/notes.txt", b"new", if_match="*")
    assert result["status_code"] == 412
    assert "does not exist" in result["message"]


@pytest.mark.unit
async def test_write_file_returns_structured_result_on_locked(mocker):
    """423 (WebDAV lock held by another client, e.g. the file is open in the
    Nextcloud web editor) is a known conflict status: return a structured
    dict, don't raise -- a caller retrying the same write automatically would
    otherwise be indistinguishable from any other transport failure."""
    from httpx2 import HTTPStatusError, Response

    client = WebDAVClient(AsyncMock(), "testuser")
    mocker.patch.object(client, "_ensure_principal_id", AsyncMock())
    resp423 = mocker.Mock(spec=Response)
    resp423.status_code = 423
    mocker.patch.object(
        client,
        "_make_request",
        AsyncMock(
            side_effect=HTTPStatusError("x", request=mocker.Mock(), response=resp423)
        ),
    )

    result = await client.write_file("Documents/notes.txt", b"new")
    assert result["status_code"] == 423
    assert "message" in result


@pytest.mark.unit
async def test_write_file_still_raises_on_other_http_errors(mocker):
    """Any status other than 412/423 keeps the pre-existing raise behavior."""
    from httpx2 import HTTPStatusError, Response

    client = WebDAVClient(AsyncMock(), "testuser")
    mocker.patch.object(client, "_ensure_principal_id", AsyncMock())
    resp500 = mocker.Mock(spec=Response)
    resp500.status_code = 500
    mocker.patch.object(
        client,
        "_make_request",
        AsyncMock(
            side_effect=HTTPStatusError("x", request=mocker.Mock(), response=resp500)
        ),
    )

    with pytest.raises(HTTPStatusError):
        await client.write_file("Documents/notes.txt", b"new")


@pytest.mark.unit
async def test_get_note_attachment_raises_on_truncated_body(mocker):
    """get_note_attachment shares the short-read guard with read_file (#965)."""
    from httpx2 import RemoteProtocolError

    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    mock_response = AsyncMock()
    mock_response.content = b"abc"  # 3 bytes
    mock_response.headers = {
        "content-type": "application/pdf",
        "content-length": "2048",
    }
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    with pytest.raises(RemoteProtocolError, match="Truncated download"):
        await client.get_note_attachment(123, "doc.pdf")


def _recording_client(base_url: str, requests: list[httpx2.Request]):
    """A real http client on ``base_url`` that records every request it sends."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(201, headers={"etag": '"new-etag"'})

    return nextcloud_httpx_client(
        base_url=base_url, transport=httpx2.MockTransport(handler)
    )


@pytest.mark.unit
@pytest.mark.parametrize("method", ["move_resource", "copy_resource"])
@pytest.mark.parametrize(
    ("base_url", "destination", "expected_suffix"),
    [
        # '#' would otherwise be read as a URL fragment and truncate (card 309).
        ("https://nc.example.com", "b/new #1.pdf", "/b/new%20%231.pdf"),
        # Non-ASCII would otherwise blow up on the ASCII-only header with
        # "'ascii' codec can't encode characters" (discussion #1337).
        (
            "https://nc.example.com",
            "b/30-39 \ud55c\uad6d\ub300\ud559\uad50/x.txt",
            "/b/30-39%20%ED%95%9C%EA%B5%AD%EB%8C%80%ED%95%99%EA%B5%90/x.txt",
        ),
        # Subpath install combined with a name that needs encoding: the
        # subpath is prefixed and the name is still encoded exactly once.
        (
            "https://nc.example.com/cloud",
            "Reports/Plan #2 (draft).txt",
            "/Reports/Plan%20%232%20%28draft%29.txt",
        ),
    ],
)
async def test_move_copy_encode_destination_header(
    method, base_url, destination, expected_suffix
):
    """MOVE/COPY carry the target in a header, so it needs the same encoding
    the request URL gets for free from httpx2."""
    requests: list[httpx2.Request] = []
    async with _recording_client(base_url, requests) as http:
        client = WebDAVClient(http, "testuser")
        client._principal_discovered = True
        await getattr(client, method)("a/old.pdf", destination)

    (request,) = requests
    prefix = httpx2.URL(base_url).raw_path.decode().rstrip("/")
    # Source is the request path; destination is the header.
    assert request.url.raw_path.decode() == (
        f"{prefix}/remote.php/dav/files/testuser/a/old.pdf"
    )
    header = request.headers["Destination"]
    header.encode("ascii")  # headers are ASCII-only; unencoded paths raise here
    assert "%25" not in header  # encoded once, not twice
    assert header == f"{prefix}/remote.php/dav/files/testuser{expected_suffix}"


# ============= Subpath installs (Nextcloud served below the domain root) =============
#
# httpx2 merges the base_url path into request URLs, but not into headers.
# sabre/dav answers 403 "out of base uri" for a Destination or If: URI without
# the subpath, so the client has to add it to every header that names a resource.


@pytest.mark.unit
@pytest.mark.parametrize("method", ["move_resource", "copy_resource"])
async def test_move_copy_destination_carries_base_url_subpath(method):
    requests: list[httpx2.Request] = []
    async with _recording_client("https://nc.example.com/cloud", requests) as http:
        client = WebDAVClient(http, "testuser")
        client._principal_discovered = True
        await getattr(client, method)("a/old.txt", "Archive 2026/new.txt")

    (request,) = requests
    assert request.url.raw_path.decode().startswith("/cloud/remote.php/dav/files/")
    assert request.headers["Destination"].startswith("/cloud/remote.php/dav/files/")
    assert request.headers["Destination"] == (
        "/cloud/remote.php/dav/files/testuser/Archive%202026/new.txt"
    )


@pytest.mark.unit
@pytest.mark.parametrize("method", ["move_resource", "copy_resource"])
async def test_destination_precondition_uri_carries_base_url_subpath(method):
    requests: list[httpx2.Request] = []
    async with _recording_client("https://nc.example.com/cloud", requests) as http:
        client = WebDAVClient(http, "testuser")
        client._principal_discovered = True
        await getattr(client, method)(
            "a/old.txt", "b/new #1.txt", overwrite=True, if_destination_match="e1"
        )

    (request,) = requests
    destination = request.headers["Destination"]
    assert destination == "/cloud/remote.php/dav/files/testuser/b/new%20%231.txt"
    assert request.headers["If"] == f'<{destination}> (["e1"])'


@pytest.mark.unit
@pytest.mark.parametrize(
    "base_url", ["https://nc.example.com", "https://nc.example.com/"]
)
@pytest.mark.parametrize("method", ["move_resource", "copy_resource"])
async def test_root_install_destination_is_unchanged(base_url, method):
    requests: list[httpx2.Request] = []
    async with _recording_client(base_url, requests) as http:
        client = WebDAVClient(http, "testuser")
        client._principal_discovered = True
        await getattr(client, method)("a/old.txt", "b/new.txt")

    (request,) = requests
    assert request.headers["Destination"] == "/remote.php/dav/files/testuser/b/new.txt"


@pytest.mark.unit
async def test_restore_from_trash_destination_carries_base_url_subpath():
    requests: list[httpx2.Request] = []
    async with _recording_client("https://nc.example.com/cloud", requests) as http:
        client = WebDAVClient(http, "testuser")
        client._principal_discovered = True
        await client.restore_from_trash("doc.txt.d1700000000")

    (request,) = requests
    assert request.method == "MOVE"
    assert request.url.raw_path.decode().startswith("/cloud/remote.php/dav/trashbin/")
    assert request.headers["Destination"] == (
        "/cloud/remote.php/dav/trashbin/testuser/restore/doc.txt.d1700000000"
    )


@pytest.mark.unit
async def test_restore_version_destination_carries_base_url_subpath():
    requests: list[httpx2.Request] = []
    async with _recording_client("https://nc.example.com/cloud", requests) as http:
        client = WebDAVClient(http, "testuser")
        client._principal_discovered = True
        await client.restore_version("doc.txt", "1700000000", file_id=42)

    (request,) = requests
    assert request.method == "MOVE"
    assert request.url.raw_path.decode().startswith("/cloud/remote.php/dav/versions/")
    assert request.headers["Destination"] == (
        "/cloud/remote.php/dav/versions/testuser/restore/target"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://nc.example.com", "/remote.php/dav/x"),
        ("https://nc.example.com/", "/remote.php/dav/x"),
        ("https://nc.example.com/cloud", "/cloud/remote.php/dav/x"),
        ("https://nc.example.com/cloud/", "/cloud/remote.php/dav/x"),
        # The base path is used as httpx2 holds it, already encoded once.
        ("https://nc.example.com/my%20cloud", "/my%20cloud/remote.php/dav/x"),
    ],
)
async def test_dav_header_uri_prefixes_base_url_path(base_url, expected):
    async with nextcloud_httpx_client(
        base_url=base_url,
        transport=httpx2.MockTransport(lambda request: httpx2.Response(500)),
    ) as http:
        client = WebDAVClient(http, "testuser")
        assert client._dav_header_uri("/remote.php/dav/x") == expected


@pytest.mark.unit
def test_build_search_xml_escapes_special_chars_in_scope():
    """A scope folder containing XML-special characters must yield a *well-formed*
    SEARCH body, not malformed XML that Nextcloud rejects with 400.

    Regression: a tagged folder whose name contains ``&`` (e.g. "Reports &
    Plans") injected a bare ``&`` into ``<d:href>``, so Nextcloud's Sabre/DAV
    parser 400'd the SEARCH and the tag-based indexing walk skipped the folder
    and *all* its descendants (silent indexing gap).
    """
    client = WebDAVClient(AsyncMock(), "testuser")
    scope = "Reports & Plans/2024"

    body = client._build_search_xml(
        scope=scope,
        where_conditions=None,
        properties=["displayname"],
        order_by=None,
        limit=None,
    )

    # 1. Must parse as well-formed XML (raised ParseError on the bare '&' before
    #    the fix).
    root = ET.fromstring(body)

    # 2. The href round-trips to the *literal* path — Sabre unescapes ``&amp;``
    #    back to ``&``, so matching is unchanged for folders without specials.
    href = root.find(".//{DAV:}href")
    assert href is not None
    assert href.text == f"/files/testuser/{scope}"

    # 3. The serialized body escapes the ampersand rather than emitting it raw.
    assert "& Plans" not in body  # no bare ampersand
    assert "&amp; Plans" in body  # escaped form present


@pytest.mark.unit
def test_build_search_xml_escapes_angle_brackets_in_scope():
    """``<`` / ``>`` in a folder name are escaped too (not just ``&``)."""
    client = WebDAVClient(AsyncMock(), "testuser")
    scope = "weird <name>"

    body = client._build_search_xml(
        scope=scope,
        where_conditions=None,
        properties=["displayname"],
        order_by=None,
        limit=None,
    )

    root = ET.fromstring(body)  # well-formed
    href = root.find(".//{DAV:}href")
    assert href is not None
    assert href.text == f"/files/testuser/{scope}"
    # Escaped forms present in the serialized body; raw angle brackets absent.
    assert "weird <name>" not in body
    assert "&lt;name&gt;" in body


@pytest.mark.unit
def test_build_search_xml_unfiltered_emits_a_predicate():
    """An unfiltered SEARCH must still carry a predicate inside ``<d:where>``.

    Regression: ``nc_webdav_search_files`` with no ``name_pattern`` /
    ``mime_type`` / ``only_favorites`` passes ``where_conditions=None``, which
    rendered as an *empty* ``<d:where></d:where>``. Nextcloud 34 answers that
    with an internal type error (HTTP 500), so "search everything under this
    folder" -- the most obvious call an MCP client can make -- failed outright
    rather than returning the folder's contents.
    """
    client = WebDAVClient(AsyncMock(), "testuser")

    body = client._build_search_xml(
        scope="Documents",
        where_conditions=None,
        properties=["displayname"],
        order_by=None,
        limit=None,
    )

    where = ET.fromstring(body).find(".//{DAV:}where")
    assert where is not None
    # The empty element is what Nextcloud rejects; any child predicate is fine.
    assert len(where) > 0, "unfiltered SEARCH emitted an empty <d:where>"


@pytest.mark.unit
def test_build_search_xml_keeps_supplied_conditions():
    """The match-all fallback must not displace a caller's own predicate."""
    client = WebDAVClient(AsyncMock(), "testuser")
    condition = "<d:eq><d:prop><oc:favorite/></d:prop><d:literal>1</d:literal></d:eq>"

    body = client._build_search_xml(
        scope="",
        where_conditions=condition,
        properties=["displayname"],
        order_by=None,
        limit=None,
    )

    where = ET.fromstring(body).find(".//{DAV:}where")
    assert where is not None
    assert [child.tag for child in where] == ["{DAV:}eq"]


@pytest.mark.unit
async def test_find_by_name_escapes_special_chars_in_pattern(mocker):
    # The filename pattern is embedded in a <d:literal>; '&'/'<'/'>' must be
    # escaped or the SEARCH body is malformed and Sabre 400s — the same bug class
    # as the scope fix. Regression for the find_by_name path.
    client = WebDAVClient(AsyncMock(), "testuser")
    mock_search = mocker.patch.object(client, "search_files", return_value=[])

    await client.find_by_name("Costs & Revenue <draft>.pdf")

    where = mock_search.call_args.kwargs["where_conditions"]
    # Well-formed once wrapped with the DAV namespace (raised ParseError pre-fix).
    ET.fromstring(f"<root xmlns:d='DAV:'>{where}</root>")
    assert "&amp;" in where and "&lt;draft&gt;" in where
    assert "Costs & Revenue" not in where  # no bare ampersand


@pytest.mark.unit
async def test_find_by_tag_escapes_special_chars_in_tag(mocker):
    # Tag names can contain '&' (e.g. "R&D"); the tag literal must be escaped too.
    client = WebDAVClient(AsyncMock(), "testuser")
    mock_search = mocker.patch.object(client, "search_files", return_value=[])

    await client.find_by_tag("R&D")

    where = mock_search.call_args.kwargs["where_conditions"]
    ET.fromstring(
        f"<root xmlns:d='DAV:' xmlns:oc='http://owncloud.org/ns'>{where}</root>"
    )
    assert "R&amp;D" in where
    assert "R&D" not in where  # no bare ampersand


@pytest.mark.unit
async def test_get_fileid_parses_oc_fileid(mocker):
    """get_fileid returns the oc:fileid of a folder path (ADR-033 Phase 3)."""
    client = WebDAVClient(AsyncMock(), "testuser")
    mocker.patch.object(client, "_ensure_principal_id", AsyncMock())
    resp = mocker.Mock()
    resp.content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/Documents/</d:href>
            <d:propstat><d:prop><oc:fileid>98765</oc:fileid></d:prop></d:propstat>
        </d:response>
    </d:multistatus>"""
    resp.raise_for_status = mocker.Mock()
    mocker.patch.object(client, "_make_request", AsyncMock(return_value=resp))

    assert await client.get_fileid("/Documents") == "98765"


@pytest.mark.unit
async def test_get_fileid_returns_none_on_404(mocker):
    """A gone/inaccessible path resolves to None so the caller degrades."""
    from httpx2 import HTTPStatusError, Response

    client = WebDAVClient(AsyncMock(), "testuser")
    mocker.patch.object(client, "_ensure_principal_id", AsyncMock())
    resp404 = mocker.Mock(spec=Response)
    resp404.status_code = 404
    mocker.patch.object(
        client,
        "_make_request",
        AsyncMock(
            side_effect=HTTPStatusError("x", request=mocker.Mock(), response=resp404)
        ),
    )

    assert await client.get_fileid("/gone") is None


@pytest.mark.unit
async def test_get_fileid_returns_none_when_absent(mocker):
    """A response with no oc:fileid element yields None, not an error."""
    client = WebDAVClient(AsyncMock(), "testuser")
    mocker.patch.object(client, "_ensure_principal_id", AsyncMock())
    resp = mocker.Mock()
    resp.content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response><d:href>/remote.php/dav/files/testuser/x/</d:href>
        <d:propstat><d:prop></d:prop></d:propstat></d:response>
    </d:multistatus>"""
    resp.raise_for_status = mocker.Mock()
    mocker.patch.object(client, "_make_request", AsyncMock(return_value=resp))

    assert await client.get_fileid("/x") is None


@pytest.mark.unit
async def test_write_file_returns_normalized_etag(mocker):
    """The PUT's ETag is surfaced so a read-modify-write loop can chain writes
    without a re-GET — which is also what narrows the concurrent-edit window."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    client._principal_discovered = True

    mock_response = AsyncMock()
    mock_response.status_code = 204
    mock_response.headers = {"etag": '"abc123"'}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    result = await client.write_file("Documents/notes.txt", b"new", if_match="old")

    # Quote-stripped, so it can be handed straight back as if_match.
    assert result["etag"] == "abc123"


@pytest.mark.unit
async def test_write_file_falls_back_to_oc_etag(mocker):
    """Nextcloud also sends OC-ETag; the standard header wins but the fallback
    keeps the round-trip working when only the vendor header is present."""
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    client._principal_discovered = True

    mock_response = AsyncMock()
    mock_response.status_code = 201
    mock_response.headers = {"oc-etag": '"vendor123"'}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    result = await client.write_file("Documents/notes.txt", b"new")

    assert result["etag"] == "vendor123"


@pytest.mark.unit
async def test_write_file_etag_is_none_when_absent(mocker):
    """A proxy that strips both headers must yield None, not an empty string —
    the caller has to know it needs a re-read before the next conditional write.
    """
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    client._principal_discovered = True

    mock_response = AsyncMock()
    mock_response.status_code = 204
    mock_response.headers = {}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    result = await client.write_file("Documents/notes.txt", b"new", if_match="old")

    assert result["etag"] is None


_ETAG_SUFFIXES = ("-gzip", "-br", "-deflate", "-zstd")


@st.composite
def transported_etags(draw):
    """An origin etag, and that etag as it may arrive after transport.

    Wrappings, all of which ``normalize_etag`` must undo: surrounding whitespace,
    the quotes, a weak ``W/`` prefix (``strip`` alone used to leave ``W/"abc``),
    and the content-coding suffix Apache's mod_deflate appends by default
    (``DeflateAlterETag AddSuffix``), which broke every conditional overwrite
    behind such a proxy.
    """
    origin = draw(
        st.text(alphabet="0123456789abcdefgipzr-", max_size=40).filter(
            lambda e: not e.endswith(_ETAG_SUFFIXES)
        )
    )
    raw = origin + draw(st.sampled_from(("", *_ETAG_SUFFIXES)))
    if draw(st.booleans()):
        raw = f'"{raw}"'
    if draw(st.booleans()):
        raw = "W/" + raw
    pad = st.text(alphabet=" \t", max_size=3)
    return draw(pad) + raw + draw(pad), origin


@pytest.mark.unit
@given(transported_etags())
@example(('"abc"', "abc"))
@example(('""', ""))
@example(('W/"abc-gzip"', "abc"))
@example(("gzip-abc", "gzip-abc"))  # only a *trailing* suffix counts
@example(("abc-gzip-gzip", "abc"))
def test_normalize_etag_recovers_the_origin_etag(case):
    raw, origin = case
    assert normalize_etag(raw) == origin


#: Arbitrary text almost never combines quotes, ``W/``, inner whitespace and
#: suffixes in the orders that defeat a single pass, so build from those parts.
_etag_fragments = st.lists(
    st.sampled_from(['"', "W/", " ", "\t", "\r", "a", "0", *_ETAG_SUFFIXES])
).map("".join)


@pytest.mark.unit
@given(st.none() | _etag_fragments | st.text())
@example('"\r0"')  # whitespace inside the quotes needed a second pass
@example('"W/abc"')
def test_normalize_etag_is_idempotent(raw):
    """The value handed out is re-normalised by the write precondition, so a
    second pass must be a no-op or the two representations drift apart."""
    once = normalize_etag(raw)
    assert normalize_etag(once) == once
    assert (once is None) == (raw is None)


@pytest.mark.unit
async def test_read_and_write_etags_use_the_same_representation(mocker):
    """read_file's etag must be directly reusable as write_file's if_match.

    Both go through normalize_etag, so the value a read hands out is exactly
    what a subsequent conditional write expects — that is the whole point of
    returning it from the write too.
    """
    header_value = '"shared123"'

    read_http = request_mock_client()
    read_client = WebDAVClient(read_http, "testuser")
    read_response = AsyncMock()
    read_response.content = b"body"
    read_response.headers = {"content-type": "text/plain", "etag": header_value}
    read_response.raise_for_status = mocker.Mock()
    read_http.request = AsyncMock(return_value=read_response)

    _, _, read_etag = await read_client.read_file("Documents/notes.txt")

    write_http = request_mock_client()
    write_client = WebDAVClient(write_http, "testuser")
    write_client._principal_discovered = True
    write_response = AsyncMock()
    write_response.status_code = 204
    write_response.headers = {"etag": header_value}
    write_response.raise_for_status = mocker.Mock()
    write_http.request = AsyncMock(return_value=write_response)

    result = await write_client.write_file(
        "Documents/notes.txt", b"new", if_match=read_etag
    )

    # Same representation in, same representation out.
    assert result["etag"] == read_etag
    assert write_http.request.call_args.kwargs["headers"]["If-Match"] == header_value


# ============= Destination preconditions on MOVE/COPY =============
#
# `If-Match` conditions the request-URI, which for MOVE/COPY is the SOURCE. To
# condition the destination you need RFC 4918 §10.4's tagged-list `If:` form.
# These assert the exact header bytes because a malformed one does not error —
# sabre's regex simply fails to capture the URI and the condition silently
# applies to the wrong resource.


def _move_client(mocker):
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    client._principal_discovered = True
    mock_response = AsyncMock()
    mock_response.status_code = 204
    mock_response.headers = {}
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)
    return client, mock_http_client


@pytest.mark.unit
@pytest.mark.parametrize("verb", ["move", "copy"])
async def test_destination_precondition_header_is_exact(mocker, verb):
    """Space after '>' and quotes inside the brackets are both load-bearing.

    sabre parses with
    /(?:\\<(?P<uri>.*?)\\>\\s)?\\(...(?:\\[(?P<etag>[^\\]]*)\\])?\\)/im — no space
    means the URI group never matches and the condition guards the request-URI
    (the source) instead. The etag keeps its quotes because the comparison is
    against Nextcloud's Node::getETag(), which returns a quoted value.
    """
    client, http = _move_client(mocker)

    await getattr(client, f"{verb}_resource")(
        "a/old.txt", "b/new.txt", overwrite=True, if_destination_match="abc123"
    )

    header = http.request.call_args.kwargs["headers"]["If"]
    assert header == '</remote.php/dav/files/testuser/b/new.txt> (["abc123"])'


@pytest.mark.unit
@pytest.mark.parametrize("verb", ["move", "copy"])
async def test_destination_precondition_uri_matches_destination_header(mocker, verb):
    """The tagged URI goes through sabre's calculateUri(), so it must be the same
    percent-encoded absolute path sent in Destination."""
    client, http = _move_client(mocker)

    await getattr(client, f"{verb}_resource")(
        "a/old.pdf", "b/new #1.pdf", overwrite=True, if_destination_match="e1"
    )

    headers = http.request.call_args.kwargs["headers"]
    assert "%23" in headers["Destination"]
    assert headers["If"] == f'<{headers["Destination"]}> (["e1"])'


@pytest.mark.unit
@pytest.mark.parametrize("verb", ["move", "copy"])
async def test_no_if_header_without_destination_etag(mocker, verb):
    """Existing callers must be byte-for-byte unaffected."""
    client, http = _move_client(mocker)

    await getattr(client, f"{verb}_resource")("a/old.txt", "b/new.txt", overwrite=True)

    assert "If" not in http.request.call_args.kwargs["headers"]


@pytest.mark.unit
@pytest.mark.parametrize("verb", ["move", "copy"])
async def test_destination_etag_with_overwrite_false_raises(mocker, verb):
    """Contradictory: the etag says which version to replace, overwrite=False
    says don't replace. Rejected rather than silently flipping the caller's flag.
    """
    client, http = _move_client(mocker)
    pending = getattr(client, f"{verb}_resource")(
        "a/old.txt", "b/new.txt", overwrite=False, if_destination_match="abc"
    )

    with pytest.raises(ValueError, match="contradictory"):
        await pending

    http.request.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("verb", ["move", "copy"])
async def test_destination_etag_star_raises(mocker, verb):
    """The tagged-list grammar has no wildcard, and 'destination must exist'
    isn't expressible — a missing tagged URI yields 404, not 412."""
    client, http = _move_client(mocker)
    pending = getattr(client, f"{verb}_resource")(
        "a/old.txt", "b/new.txt", overwrite=True, if_destination_match="*"
    )

    with pytest.raises(ValueError, match="not expressible"):
        await pending

    http.request.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("verb", ["move", "copy"])
async def test_412_with_destination_etag_says_destination_changed(mocker, verb):
    """Without an etag a 412 means 'exists and overwrite is false'; with one it
    means 'changed since you read it'. The messages must not be confused."""
    client, http = _move_client(mocker)
    response = mocker.Mock(status_code=412)
    http.request = AsyncMock(
        side_effect=HTTPStatusError("412", request=mocker.Mock(), response=response)
    )

    result = await getattr(client, f"{verb}_resource")(
        "a/old.txt", "b/new.txt", overwrite=True, if_destination_match="stale"
    )

    assert result["status_code"] == 412
    assert "changed since that etag" in result["message"]
    # The files-only limitation is surfaced, not hidden.
    assert "directory destination" in result["message"]


@pytest.mark.unit
@pytest.mark.parametrize("verb", ["move", "copy"])
async def test_404_with_destination_etag_is_reported_as_ambiguous(mocker, verb):
    """sabre's getNodeForPath on a missing tagged URI raises NotFound -> 404, so
    a 404 here no longer unambiguously means 'source missing'."""
    client, http = _move_client(mocker)
    response = mocker.Mock(status_code=404)
    http.request = AsyncMock(
        side_effect=HTTPStatusError("404", request=mocker.Mock(), response=response)
    )

    result = await getattr(client, f"{verb}_resource")(
        "a/old.txt", "b/new.txt", overwrite=True, if_destination_match="e1"
    )

    assert result["status_code"] == 404
    assert "destination whose etag was asserted" in result["message"]


@pytest.mark.unit
@pytest.mark.parametrize("verb", ["move", "copy"])
async def test_404_without_destination_etag_keeps_original_message(mocker, verb):
    """The unambiguous case must not inherit the hedged wording."""
    client, http = _move_client(mocker)
    response = mocker.Mock(status_code=404)
    http.request = AsyncMock(
        side_effect=HTTPStatusError("404", request=mocker.Mock(), response=response)
    )

    result = await getattr(client, f"{verb}_resource")("a/old.txt", "b/new.txt")

    assert result["message"] == "Source resource not found"


@pytest.mark.unit
async def test_list_directory_requests_and_parses_fileid(mocker):
    """list_directory must request <oc:fileid/> and expose it.

    The file id is the only stable identity a browser deep link can use
    (/index.php/f/<id>) -- paths move and rename. The property was previously
    never requested, so FileInfo.file_id was always None for listings even
    though the model declared it; parity with the search/find paths.
    """
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    xml_content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/</d:href>
            <d:propstat>
                <d:prop>
                    <d:resourcetype><d:collection/></d:resourcetype>
                </d:prop>
            </d:propstat>
        </d:response>
        <d:response>
            <d:href>/remote.php/dav/files/testuser/notes.txt</d:href>
            <d:propstat>
                <d:prop>
                    <d:displayname>notes.txt</d:displayname>
                    <d:getcontentlength>10</d:getcontentlength>
                    <d:resourcetype/>
                    <oc:fileid>12345</oc:fileid>
                </d:prop>
            </d:propstat>
        </d:response>
    </d:multistatus>"""

    mock_response = AsyncMock()
    mock_response.content = xml_content
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    items = await client.list_directory("")

    # The PROPFIND body must ask for it, or the property never arrives.
    sent_body = mock_http_client.request.call_args.kwargs["content"]
    assert "fileid" in sent_body

    by_name = {item["name"]: item for item in items}
    assert by_name["notes.txt"]["file_id"] == 12345


@pytest.mark.unit
async def test_list_directory_survives_a_non_numeric_fileid(mocker):
    """A bad fileid costs that entry its link, not the whole listing.

    file_id only feeds a deep link, and the int() cast sits inside
    list_directory's catch-all handler -- so without this guard one malformed
    property would turn a core read into "unexpected error listing directory".
    """
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")

    xml_content = b"""<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response>
            <d:href>/remote.php/dav/files/testuser/</d:href>
            <d:propstat>
                <d:prop>
                    <d:resourcetype><d:collection/></d:resourcetype>
                </d:prop>
            </d:propstat>
        </d:response>
        <d:response>
            <d:href>/remote.php/dav/files/testuser/notes.txt</d:href>
            <d:propstat>
                <d:prop>
                    <d:displayname>notes.txt</d:displayname>
                    <d:resourcetype/>
                    <oc:fileid>not-a-number</oc:fileid>
                </d:prop>
            </d:propstat>
        </d:response>
    </d:multistatus>"""

    mock_response = AsyncMock()
    mock_response.content = xml_content
    mock_response.raise_for_status = mocker.Mock()
    mock_http_client.request = AsyncMock(return_value=mock_response)

    items = await client.list_directory("")

    by_name = {item["name"]: item for item in items}
    assert by_name["notes.txt"]["file_id"] is None


@pytest.mark.unit
@given(
    st.text(
        # Characters XML 1.0 can carry. A literal \r is normalised to \n by
        # any XML parser, so it is not round-trippable by construction.
        st.characters(blacklist_categories=("Cs", "Cc")) | st.sampled_from("\t\n")
    )
)
@example("Costs & Revenue%")  # raised ParseError before escaping
@example("<draft>%")
@example("%vector-index%")  # `%` is SEARCH syntax, not XML: left alone
def test_like_predicate_carries_any_literal_verbatim(value):
    """Every caller-supplied literal is escaped by construction: the predicate
    is well-formed and the server reads back exactly the value given."""
    predicate = like_predicate("d:displayname", value)

    root = ET.fromstring(f"<root xmlns:d='DAV:'>{predicate}</root>")
    literal = root.find(".//{DAV:}literal")
    assert literal is not None
    assert (literal.text or "") == value


# ── PROPFIND listing: faithful parse ────────────────────────────────────

#: Text an XML 1.0 element can carry back unchanged: no control characters
#: (the parser folds ``\r``), surrogates or non-characters.
_xml_text = st.text(
    st.characters(codec="utf-8", exclude_categories=("Cc", "Cs", "Cn")),
    min_size=1,
    max_size=15,
)


def _prop(tag: str, text: str | None) -> str:
    return "" if text is None else f"<{tag}>{xml_escape(text)}</{tag}>"


@st.composite
def listed_entries(draw, path: str):
    """``(<d:response> for one child, the item list_directory should report)``."""
    name = draw(
        st.text(
            st.characters(
                codec="utf-8",
                exclude_categories=("Cc", "Cs", "Cn"),
                exclude_characters="/",
            ),
            min_size=1,
            max_size=15,
        )
    )
    is_dir = draw(st.booleans())
    size = draw(st.none() | st.integers(min_value=0, max_value=2**63))
    content_type = draw(st.none() | _xml_text)
    modified = draw(st.none() | _xml_text)
    etag_raw, etag = draw(st.none().map(lambda _: (None, None)) | transported_etags())
    fileid = draw(
        st.none().map(lambda _: (None, None))
        | st.integers().map(lambda n: (str(n), n))
        # Non-numeric costs the deep link only, never the listing.
        | _xml_text.filter(lambda t: not any(c.isdigit() for c in t)).map(
            lambda t: (t, None)
        )
    )
    href = (
        "/remote.php/dav/files/alice/" + quote(name, safe="") + ("/" if is_dir else "")
    )
    xml = (
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
        + (
            "<d:resourcetype><d:collection/></d:resourcetype>"
            if is_dir
            else "<d:resourcetype/>"
        )
        + _prop("d:getcontentlength", None if size is None else str(size))
        + _prop("d:getcontenttype", content_type)
        + _prop("d:getlastmodified", modified)
        + _prop("d:getetag", etag_raw)
        + _prop("oc:fileid", fileid[0])
        + "</d:prop></d:propstat></d:response>"
    )
    item = {
        "name": name,
        "path": f"{path}/{name}" if path else name,
        "is_directory": is_dir,
        # The parser's decision: a file without getcontentlength reads as 0.
        "size": None if is_dir else (size or 0),
        "content_type": content_type,
        "last_modified": modified,
        # An empty <d:getetag/> carries no etag at all.
        "etag": etag if etag_raw else None,
        "file_id": fileid[1],
    }
    return xml, item


@st.composite
def listings(draw):
    """A PROPFIND Depth:1 body, the path it lists, and the items it holds."""
    path = draw(st.sampled_from(["", "Docs", "Docs/Sub"]))
    entries = draw(st.lists(listed_entries(path), max_size=3))
    body = (
        '<?xml version="1.0"?>'
        '<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
        # The first response is the listed directory itself.
        "<d:response><d:href>/remote.php/dav/files/alice/</d:href>"
        "<d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype>"
        "</d:prop></d:propstat></d:response>"
        + "".join(xml for xml, _ in entries)
        + "</d:multistatus>"
    )
    return body.encode(), path, [item for _, item in entries]


@pytest.mark.unit
@given(listings())
async def test_list_directory_reports_exactly_the_listed_properties(case):
    body, path, expected = case
    async with nextcloud_httpx_client(
        base_url="https://nc.example.com",
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(207, content=body)
        ),
    ) as http:
        client = WebDAVClient(http, "alice")
        client._principal_discovered = True
        assert await client.list_directory(path) == expected


@pytest.mark.unit
async def test_read_file_range_sends_range_and_reads_the_total_size(mocker):
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    response = mocker.Mock(
        status_code=206,
        content=b"cdef",
        headers={
            "content-range": "bytes 2-5/10",
            "content-length": "4",
            "etag": '"e1"',
        },
    )
    mock_http_client.request = AsyncMock(return_value=response)

    data, total, etag = await client.read_file_range("doc.pdf", 2, 4)

    assert (data, total, etag) == (b"cdef", 10, "e1")
    assert mock_http_client.request.call_args.kwargs["headers"]["Range"] == "bytes=2-5"


@pytest.mark.unit
async def test_read_file_range_slices_a_whole_file_when_range_is_ignored(mocker):
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    response = mocker.Mock(
        status_code=200, content=b"abcdefghij", headers={"content-length": "10"}
    )
    mock_http_client.request = AsyncMock(return_value=response)

    assert await client.read_file_range("doc.pdf", 8, 4) == (b"ij", 10, None)


@pytest.mark.unit
async def test_read_file_range_reads_past_the_end_as_an_empty_page(mocker):
    """416 Range Not Satisfiable: an empty file, or an offset at the end."""
    from httpx2 import HTTPStatusError

    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    response = mocker.Mock(status_code=416, headers={"content-range": "bytes */0"})
    error = HTTPStatusError("416", request=mocker.Mock(), response=response)
    mocker.patch.object(client, "_make_request", AsyncMock(side_effect=error))

    assert await client.read_file_range("empty.pdf", 0, 4) == (b"", 0, None)


@pytest.mark.unit
async def test_read_file_range_reports_an_unknown_total_as_none(mocker):
    mock_http_client = request_mock_client()
    client = WebDAVClient(mock_http_client, "testuser")
    response = mocker.Mock(
        status_code=206, content=b"ab", headers={"content-length": "2"}
    )
    mock_http_client.request = AsyncMock(return_value=response)

    assert await client.read_file_range("doc.pdf", 0, 2) == (b"ab", None, None)


@pytest.mark.unit
@given(st.text())
def test_range_total_never_raises_on_any_content_range(header):
    response = Mock(headers={"content-range": header})
    total = _range_total(response)
    assert total is None or (isinstance(total, int) and total >= 0)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("header", "total"),
    [
        ("bytes 0-1/10", 10),
        ("bytes */0", 0),
        ("bytes */*", None),
        ("bytes 0-1/²", None),
        ("", None),
    ],
)
def test_range_total_reads_only_an_ascii_total(header, total):
    assert _range_total(Mock(headers={"content-range": header})) == total
