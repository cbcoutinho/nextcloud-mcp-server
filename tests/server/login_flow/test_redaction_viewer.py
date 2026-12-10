"""End-to-end: SAR's redaction viewer on the login-flow server (ADR-044 §7).

The view's page is driven by a host; here the test client makes the same
calls the page does: open with a proposal, detect, preview, save a copy. The
``mcp-login-flow`` service runs SAR with ``EMBEDDING_GATEWAY_URL`` pointed at
the ``ner-stub`` service, which "detects" a fixed set of synthetic names.
"""

import base64
import uuid

import pymupdf
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.login_flow]

LAUNCH = "nextcloud-mcp/launch"


def _pdf(lines: list[str]) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page()
        for i, line in enumerate(lines):
            page.insert_text((72, 72 + 18 * i), line, fontsize=11)
        return doc.tobytes()


def _text(data: bytes) -> str:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return "".join(page.get_text() for page in doc)


def _ok(result) -> dict:
    assert result.is_error is False, result.content
    return result.structured_content


@pytest.fixture
async def letter(nc_client):
    folder = f"/Redact-e2e-{uuid.uuid4().hex[:8]}"
    await nc_client.webdav.create_directory(folder)
    path = f"{folder}/letter.pdf"
    await nc_client.webdav.write_file(
        path,
        _pdf(["Letter re Karen Smith", "Write to karen@example.org", "Kind regards"]),
        content_type="application/pdf",
    )
    try:
        yield folder, int(await nc_client.webdav.get_fileid(path))
    finally:
        await nc_client.webdav.delete_resource(folder)


async def test_core_opens_read_only_and_sar_offers_redaction(nc_mcp_login_flow_client):
    tools = {t.name: t for t in (await nc_mcp_login_flow_client.list_tools()).tools}

    assert "redact_text" not in tools["open_document"].input_schema["properties"]
    assert not {"detect_personal_data", "preview_changes", "apply_changes"} & set(tools)
    launch = (tools["sar_open_redaction"].meta or {})[LAUNCH]
    assert launch["placement"] == "file_action"
    assert launch["applies_to"] == {"mime_types": ["application/pdf"]}


async def test_propose_detect_preview_and_save_a_redacted_copy(
    nc_mcp_login_flow_client, nc_client, letter
):
    mcp = nc_mcp_login_flow_client
    folder, file_id = letter

    opened = _ok(
        await mcp.call_tool(
            "sar_open_redaction", {"file_id": file_id, "redact_text": ["Karen Smith"]}
        )
    )
    assert opened["staged_regions"] and opened["can"] == {"save": True}
    assert opened["detect_available"] is True

    detected = _ok(
        await mcp.call_tool("sar_detect_personal_data", {"file_id": file_id})
    )
    assert detected["groups"], detected  # the email at least, matched locally

    changes = [
        {"kind": "redact", "page": r["page"], "bbox": r["bbox"]}
        for r in opened["staged_regions"] + detected["staged_regions"]
    ]
    preview = _ok(
        await mcp.call_tool(
            "sar_preview_changes",
            {"file_id": file_id, "changes": changes, "etag": opened["etag"]},
        )
    )
    previewed = _text(base64.b64decode(preview["data_b64"]))
    assert "Karen Smith" not in previewed and "karen@example.org" not in previewed

    saved = _ok(
        await mcp.call_tool(
            "sar_apply_changes",
            {"file_id": file_id, "changes": changes, "etag": opened["etag"]},
        )
    )
    assert saved["path"].lstrip("/") == f"{folder}/letter-redacted.pdf".lstrip("/")
    copy, _, _ = await nc_client.webdav.read_file(saved["path"])
    text = _text(copy)
    assert "Karen Smith" not in text and "karen@example.org" not in text
    assert "Kind regards" in text
    original, _, _ = await nc_client.webdav.read_file(f"{folder}/letter.pdf")
    assert "Karen Smith" in _text(original)
