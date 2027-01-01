"""ODF (``.odt``/``.ods``/``.odp``) read in-process via odfkit.

Real minimal ODF containers built with zipfile — the house rule of exercising
a real parser on real bytes (as tests/support/cfb_writer.py does for .msg),
not mocks of the format.
"""

import io
import zipfile

import pytest

from nextcloud_mcp_server.document_processors.base import ProcessorError
from nextcloud_mcp_server.document_processors.odf import (
    ODP_MIME,
    ODS_MIME,
    ODT_MIME,
    OdfProcessor,
)

pytestmark = pytest.mark.unit

_NSDECL = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
    'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
    'xmlns:presentation="urn:oasis:names:tc:opendocument:xmlns:presentation:1.0"'
)
_MIME = {
    "odt": "application/vnd.oasis.opendocument.text",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation",
}
_BODY_TAG = {"odt": "text", "ods": "spreadsheet", "odp": "presentation"}


def _odf(kind: str, inner: str, *, title: str | None = None) -> bytes:
    """A minimal ODF container: mimetype + content.xml (+ meta.xml)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", _MIME[kind])
        zf.writestr(
            "content.xml",
            f"<office:office {_NSDECL}><office:body>"
            f"<office:{_BODY_TAG[kind]}>{inner}</office:{_BODY_TAG[kind]}>"
            "</office:body></office:office>",
        )
        if title is not None:
            zf.writestr(
                "meta.xml",
                "<office:document-meta "
                'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                f"<office:meta><dc:title>{title}</dc:title></office:meta>"
                "</office:document-meta>",
            )
    return buf.getvalue()


async def test_odt_renders_headings_paragraphs_and_tables() -> None:
    doc = _odf(
        "odt",
        '<text:h text:outline-level="1">Zebrafish husbandry</text:h>'
        "<text:p>Feeding the shoal twice daily.</text:p>"
        "<table:table>"
        "<table:table-row>"
        "<table:table-cell><text:p>Tank</text:p></table:table-cell>"
        "<table:table-cell><text:p>Temp</text:p></table:table-cell>"
        "</table:table-row>"
        "<table:table-row>"
        "<table:table-cell><text:p>3</text:p></table:table-cell>"
        "<table:table-cell><text:p>28.5</text:p></table:table-cell>"
        "</table:table-row>"
        "</table:table>",
        title="Lab notebook",
    )
    result = await OdfProcessor().process(doc, ODT_MIME)
    assert result.success
    assert "# Zebrafish husbandry" in result.text
    assert "Feeding the shoal twice daily." in result.text
    assert "| Tank | Temp |" in result.text
    assert "28.5" in result.text
    assert result.metadata["parse_mode"] == "markdown"
    assert result.metadata["odf_kind"] == "odt"
    assert result.metadata["title"] == "Lab notebook"


async def test_ods_renders_sheet_cells() -> None:
    doc = _odf(
        "ods",
        '<table:table table:name="Temps">'
        "<table:table-row>"
        '<table:table-cell office:value-type="string">'
        "<text:p>Species</text:p>"
        "</table:table-cell>"
        '<table:table-cell office:value-type="float" office:value="28.5">'
        "<text:p>28.5</text:p>"
        "</table:table-cell>"
        "</table:table-row>"
        "</table:table>",
    )
    result = await OdfProcessor().process(doc, ODS_MIME)
    assert result.success
    assert "Species" in result.text
    assert "28.5" in result.text
    assert result.metadata["odf_kind"] == "ods"


async def test_odp_renders_slide_text() -> None:
    doc = _odf(
        "odp",
        '<draw:page><draw:frame presentation:class="title">'
        "<text:p>Quarterly</text:p>"
        "</draw:frame></draw:page>"
        "<draw:page><draw:frame>"
        "<text:p>Revenue is up</text:p>"
        "</draw:frame></draw:page>",
    )
    result = await OdfProcessor().process(doc, ODP_MIME)
    assert result.success
    assert "Quarterly" in result.text
    assert "Revenue is up" in result.text
    assert result.metadata["odf_kind"] == "odp"


async def test_broken_container_is_processor_error() -> None:
    with pytest.raises(ProcessorError):
        await OdfProcessor().process(b"definitely not a ZIP container", ODT_MIME)


async def test_missing_content_part_is_processor_error() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", _MIME["odt"])
    with pytest.raises(ProcessorError):
        await OdfProcessor().process(buf.getvalue(), ODT_MIME)


async def test_unknown_elements_degrade_not_raise() -> None:
    # odfkit's contract: only genuinely broken containers raise; unusual but
    # well-formed content degrades. The processor must not turn that into a
    # failure.
    doc = _odf(
        "odt",
        "<text:p>Kept</text:p>"
        '<unknown:widget xmlns:unknown="urn:example:unknown">dropped</unknown:widget>',
    )
    result = await OdfProcessor().process(doc, ODT_MIME)
    assert result.success
    assert "Kept" in result.text


async def test_health_check_passes_with_odfkit_installed() -> None:
    assert await OdfProcessor().health_check()


def test_registered_in_the_builtin_registry() -> None:
    from nextcloud_mcp_server.document_processors import get_registry

    registry = get_registry()
    assert "odf" in registry.list_processors()
    processor = registry.find_processor(ODT_MIME)
    assert processor is not None
    assert processor.name == "odf"
