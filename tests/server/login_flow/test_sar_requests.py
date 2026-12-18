"""End-to-end: subject access requests on the login-flow server (ADR-040, ADR-046).

Login flow is the deployment Astrolabe Cloud runs, and the one that exercises the
production paths: requests are read and changed, redacted and shared with each
user's stored app password, not env credentials.

The ``mcp-login-flow`` compose service points ``EMBEDDING_GATEWAY_URL`` at the
``ner-stub`` service (``tests/fixtures/ner_stub.py``), which "detects" a fixed
set of synthetic names. Each test indexes a document, takes a request through
collecting, review and redaction, and reads the archive back from Nextcloud.
"""

import io
import json
import uuid
import zipfile

import anyio
import httpx2
import pymupdf
import pytest

from nextcloud_mcp_server.config import get_settings
from tests.integration._search_helpers import document_is_searchable

pytestmark = [pytest.mark.integration, pytest.mark.login_flow]

SEARCH = "http://localhost:8004/api/v1/search"
ROOT = "/Subject access requests"
INDEX_TIMEOUT_SECONDS = 180
EXPORT_TIMEOUT_SECONDS = 120
POLL_INTERVAL_SECONDS = 3
LEAKS = ("Karen", "Smith", "Tom Brown", "karen@example.org", "Mill Lane", "XA9 8QT")


def _pdf_text(data: bytes) -> str:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return "".join(page.get_text() for page in doc)


async def _wait_indexed(mcp, term: str, note_id: int | None = None) -> None:
    with anyio.move_on_after(INDEX_TIMEOUT_SECONDS) as scope:
        while not await document_is_searchable(mcp, term, note_id=note_id):
            await anyio.sleep(POLL_INTERVAL_SECONDS)
    if scope.cancelled_caught:
        pytest.fail(f"document not indexed within {INDEX_TIMEOUT_SECONDS}s")


async def _tool(mcp, name: str, /, **arguments) -> dict:
    return _tool_json(await mcp.call_tool(f"sar_request_{name}", arguments))


async def _refusal(mcp, name: str, /, **arguments) -> str:
    result = await mcp.call_tool(f"sar_request_{name}", arguments)
    assert result.is_error is True
    return result.content[0].text


async def _redact(mcp, request_id: int) -> dict:
    """Send the request for review and redact it; the finished run."""
    await _tool(mcp, "transition", request_id=request_id, transition="submit")
    await _tool(mcp, "transition", request_id=request_id, transition="redact")
    with anyio.fail_after(EXPORT_TIMEOUT_SECONDS):
        while (data := await _tool(mcp, "get", request_id=request_id))["basket"][
            "state"
        ] == "redacting":
            await anyio.sleep(POLL_INTERVAL_SECONDS)
    assert data["basket"]["state"] == "audit", data["basket"]["runs"]
    return data["basket"]["runs"][-1]


async def _archive(nc_client, path: str) -> zipfile.ZipFile:
    content, _, _ = await nc_client.webdav.read_file(path)
    return zipfile.ZipFile(io.BytesIO(content))


def _tool_json(result) -> dict:
    assert result.is_error is False, result.content
    return json.loads(result.content[0].text)


@pytest.fixture
async def workspace(nc_client):
    """A request name of its own, and a note naming the subject and others."""
    term = f"zorblat{uuid.uuid4().hex[:12]}"
    name = f"SAR-e2e-{uuid.uuid4().hex[:8]}"
    note = await nc_client.notes.create_note(
        title=f"Letter re Karen Smith {term}",
        content=(
            f"Jane Doe met Karen Smith about {term}. Karen wrote from "
            "karen@example.org. Later Smith left; Tom Brown took notes. "
            "Karen lives at 14 Mill Lane, XA9 8QT."
        ),
        category="",
    )
    try:
        yield term, name, note
    finally:
        await nc_client.notes.delete_note(note["id"])
        await nc_client.webdav.delete_resource(f"{ROOT}/{name}")


def _assert_redacted(zf: zipfile.ZipFile, term: str) -> None:
    names = zf.namelist()
    assert "index.pdf" in names and "searches.pdf" in names
    (doc_name,) = [n for n in names if n.startswith("documents/")]
    assert "Karen" not in doc_name and "[PERSON_1]" in doc_name
    everything = " ".join(_pdf_text(zf.read(n)) for n in names)
    for leak in LEAKS:
        assert leak not in everything, leak
    assert "Jane Doe" in everything
    assert "[EMAIL_1]" in everything
    assert "[ADDRESS_1]" in everything  # the postcode may be a second one
    # A bare "Karen" / "Smith" is the same person as "Karen Smith".
    assert "[PERSON_2]" in everything  # Tom Brown
    assert "[PERSON_3]" not in everything
    assert "[PERSON_1]'s letter" in _pdf_text(zf.read("index.pdf"))
    # The query log includes a search that found nothing.
    assert "no hits here" in _pdf_text(zf.read("searches.pdf"))


async def test_a_request_is_redacted_shared_and_disclosed(
    nc_mcp_login_flow_client, bob_login_flow_mcp_client, nc_client, workspace
):
    term, name, note = workspace
    mcp, bob = nc_mcp_login_flow_client, bob_login_flow_mcp_client
    await _wait_indexed(mcp, term, note_id=note["id"])

    request_id = (await _tool(mcp, "create", name=name, subject=["Jane Doe"]))[
        "basket_id"
    ]
    document = {
        "doc_type": "note",
        "doc_id": note["id"],
        "reason": "Karen Smith's letter mentions the subject",
    }
    await _tool(mcp, "items", request_id=request_id, add=[document], query=term)
    await _tool(mcp, "items", request_id=request_id, query="no hits here")

    run = await _redact(mcp, request_id)
    assert run["summary"]["archive_path"] == f"{ROOT}/{name}/{name}-v1.zip"
    _assert_redacted(await _archive(nc_client, run["summary"]["archive_path"]), term)

    # Nobody else sees it until it is shared, and its folder with it.
    assert "no basket" in await _refusal(bob, "get", request_id=request_id)
    people = (await _tool(mcp, "people", query="bob"))["people"]
    assert "bob" in [p["member"] for p in people]
    share = {"request_id": request_id, "member": "bob"}
    await _tool(mcp, "share", **share, role="viewer")
    seen = await _tool(bob, "get", request_id=request_id)
    assert (seen["role"], seen["items_total"]) == ("viewer", 1)
    rework = {"request_id": request_id, "transition": "rework"}
    assert "to view" in await _refusal(bob, "transition", **rework)

    # As an editor, bob redacts it again, into the folder shared with them. The
    # note is not theirs, so it is reported as failed, never left out silently.
    await _tool(mcp, "share", **share, role="editor")
    await _tool(bob, "transition", **rework)
    await _tool(bob, "transition", request_id=request_id, transition="redact")
    with anyio.fail_after(EXPORT_TIMEOUT_SECONDS):
        while (seen := await _tool(bob, "get", request_id=request_id))["basket"][
            "state"
        ] == "redacting":
            await anyio.sleep(POLL_INTERVAL_SECONDS)
    second = seen["basket"]["runs"][-1]
    assert (second["started_by"], second["counts"]) == ("bob", {"failed": 1})

    await _tool(mcp, "unshare", **share)
    assert "no basket" in await _refusal(bob, "get", request_id=request_id)


def _three_page_pdf(term: str) -> bytes:
    doc = pymupdf.open()
    for n, line in enumerate(
        (
            f"Page one {term}: Jane Doe started on the ward.",
            f"Page two {term}: Karen Smith raised a concern about Jane Doe.",
            f"Page three {term}: Tom Brown closed the case.",
        ),
        1,
    ):
        page = doc.new_page()
        page.insert_text((72, 72), line)
        page.insert_text((72, 100), f"End of page {n}.")
    return doc.tobytes()


async def test_a_page_range_of_an_indexed_pdf(
    nc_mcp_login_flow_client, login_flow_static_client_token, nc_client
):
    """A page range exports only those pages of an indexed PDF: the original,
    cut to those pages and redacted in place."""
    mcp = nc_mcp_login_flow_client
    term = f"quorvex{uuid.uuid4().hex[:12]}"
    name = f"SAR-e2e-{uuid.uuid4().hex[:8]}"
    folder, elsewhere = f"/{name}", f"/{name}/empty"
    await nc_client.webdav.create_directory(folder)
    await nc_client.webdav.create_directory(elsewhere)
    await nc_client.webdav.write_file(
        f"{folder}/scan.pdf", _three_page_pdf(term), "application/pdf"
    )
    file_id = (await nc_client.webdav.get_file_info(f"{folder}/scan.pdf"))["id"]
    # Files are indexed only when tagged.
    tag = await nc_client.webdav.get_or_create_tag(
        name=get_settings().vector_sync_tag, user_visible=True, user_assignable=True
    )
    await nc_client.webdav.assign_tag_to_file(file_id, tag["id"])
    try:
        await _wait_indexed(mcp, term)
        # The folder finds it, another does not.
        for scope, ids in ((folder, [str(file_id)]), (elsewhere, [])):
            found = await _tool(
                mcp, "search", query=term, doc_types=["file"], folders=[scope]
            )
            assert [str(r["id"]) for r in found["results"]] == ids
        # GH #1982 on the plain search route: a missing folder is a 400.
        headers = {"Authorization": f"Bearer {login_flow_static_client_token}"}
        async with httpx2.AsyncClient(timeout=30.0, headers=headers) as http:
            missing = await http.post(
                SEARCH,
                json={
                    "query": term,
                    "algorithm": "bm25",
                    "path_prefixes": [f"{folder}/nope"],
                },
            )
        assert missing.status_code == 400, missing.text
        assert missing.json()["folders"] == [f"{folder}/nope"]

        request_id = (await _tool(mcp, "create", name=name, subject=["Jane Doe"]))[
            "basket_id"
        ]
        pages = {"page_start": 2, "page_end": 2}
        document = {"doc_type": "file", "doc_id": file_id, **pages}
        await _tool(mcp, "items", request_id=request_id, add=[document], query=term)
        run = await _redact(mcp, request_id)
        assert run["summary"]["rendering"] == {"original_layout": 1, "text": 0}
        zf = await _archive(nc_client, run["summary"]["archive_path"])
        (exported,) = [n for n in zf.namelist() if n.startswith("documents/")]
        text = _pdf_text(zf.read(exported))
        assert "Page two" in text and "Jane Doe" in text
        # The name is under a plain black box: no placeholder printed on it.
        assert "Karen" not in text and "Smith" not in text
        assert "[PERSON_" not in text and "raised a concern" in text
        # Only the requested page: neither neighbour made it into the export.
        with pymupdf.open(stream=zf.read(exported), filetype="pdf") as doc:
            assert doc.page_count == 1
        index = _pdf_text(zf.read("index.pdf"))
        assert "2-2" in index and "Original layout" in index
    finally:
        await nc_client.webdav.delete_resource(folder)
        await nc_client.webdav.delete_resource(f"{ROOT}/{name}")
