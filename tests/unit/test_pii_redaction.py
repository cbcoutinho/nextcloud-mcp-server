"""Unit tests for regex PII redaction of tool results.

All identifiers below are invented or are published test/example values.
"""

import json
from unittest.mock import patch

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent

from nextcloud_mcp_server.config_validators import validate_configuration
from nextcloud_mcp_server.pii_redaction import (
    PIIConfigError,
    build_redactor,
    redact_tool_result,
)

pytestmark = pytest.mark.unit

R = build_redactor()


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("mail anna.rossi+x@example.co.uk now", "email"),
        ("IBAN IT60X0542811101000000123456 ok", "iban"),
        ("iban IT60 X054 2811 1010 0000 0123 456 ok", "iban"),
        ("DE89 3704 0044 0532 0130 00", "iban"),
        ("card 4111 1111 1111 1111 end", "credit_card"),
        ("card 4111-1111-1111-1111 end", "credit_card"),
        ("cf RSSMRA85T10A562S fine", "codice_fiscale"),
        ("cf rssmra85t10a562s fine", "codice_fiscale"),
        ("P.IVA 12345678903 e", "partita_iva"),
        ("P.IVA IT12345678903 e", "partita_iva"),
        ("tel +39 333 1234567", "phone"),
        ("tel +393331234567", "phone"),
        ("tel 333 123 4567", "phone"),
        ("tel 3331234567", "phone"),
        ("tel 011 1234567", "phone"),
        ("tel 0039 333 1234567", "phone"),
        ("call +44 20 7946 0958 today", "phone"),
        ("host 192.168.10.42 up", "ipv4"),
    ],
)
def test_detects(text, name):
    out = R.redact_text(text)
    assert f"<anonymised_{name}_1>" in out
    assert out != text


def test_codice_fiscale_omocodia():
    # Omocodic form of a valid code: digits replaced by LMNPQRSTUV, check character recomputed.
    assert "<anonymised_codice_fiscale_1>" in R.redact_text("RSSMRA85T10A56NH")


@pytest.mark.parametrize(
    "text",
    [
        "IT60X0542811101000000123457",  # bad IBAN checksum
        "4111 1111 1111 1112",  # fails Luhn
        "1111 1111 1111 1111",  # Luhn-valid but a single repeated digit
        "RSSMRA85T10A562X",  # bad CF check character
        "12345678900",  # bad partita IVA checksum
        "999.168.1.1",  # not an IPv4 address
        "1.2.3",  # not an IPv4 address
        "etag 0123456789abcdef file id 12345 ts 1766178000",
        "2026-12-19T21:08:02Z",
        "version 0.209.0",
        "user@localhost",
        "00000000012",
        "0123456789",  # zero-padded id: landline needs a separator
    ],
)
def test_leaves_alone(text):
    assert R.redact_text(text) == text


def test_iban_is_not_split_by_card_or_phone():
    out = R.redact_text("pay IT60X0542811101000000123456 please")
    assert out == "pay <anonymised_iban_1> please"


def test_multiple_in_one_string():
    out = R.redact_text("a@b.it, 4111111111111111, 10.0.0.1")
    assert (
        out == "<anonymised_email_1>, <anonymised_credit_card_1>, <anonymised_ipv4_1>"
    )


def test_pattern_subset():
    only_email = build_redactor("email")
    out = only_email.redact_text("a@b.it 10.0.0.1")
    assert out == "<anonymised_email_1> 10.0.0.1"


def test_custom_pattern():
    r = build_redactor("email", '{"employee_id": "EMP-\\\\d{6}"}')
    assert r.redact_text("see EMP-123456") == "see <anonymised_employee_id_1>"


@pytest.mark.parametrize(
    ("patterns", "custom", "fragment"),
    [
        ("emial", "", "unknown pattern"),
        ("", "not json", "not valid JSON"),
        ("", '["x"]', "JSON object"),
        ("", '{"Bad Name": "x"}', "must match"),
        ("", '{"email": "x"}', "clashes"),
        ("", '{"x": "("}', "invalid regex"),
    ],
)
def test_bad_config_raises(patterns, custom, fragment):
    with pytest.raises(PIIConfigError, match=fragment):
        build_redactor(patterns, custom)


def test_redact_value_walks_nested_strings_not_keys():
    out = R.redact_value({"a@b.it": ["x a@b.it", {"n": 5, "m": "ok"}], "k": None})
    assert out == {"a@b.it": ["x <anonymised_email_1>", {"n": 5, "m": "ok"}], "k": None}


def test_tool_result_call_tool_result_shape():
    result = CallToolResult(
        content=[
            TextContent(type="text", text=json.dumps({"mail": "a@b.it"})),
            ImageContent(type="image", data="QUJD", mime_type="image/png"),
        ],
        structured_content={"mail": "a@b.it", "n": 1},
    )
    out = redact_tool_result(result, R)
    assert "a@b.it" not in out.content[0].text
    assert json.loads(out.content[0].text) == {"mail": "<anonymised_email_1>"}
    assert out.content[1] is result.content[1]
    assert out.structured_content == {"mail": "<anonymised_email_1>", "n": 1}
    assert result.structured_content["mail"] == "a@b.it"  # input not mutated


def test_tool_result_legacy_shapes():
    block = TextContent(type="text", text="a@b.it")
    assert redact_tool_result([block], R)[0].text == "<anonymised_email_1>"
    unstructured, structured = redact_tool_result(([block], {"m": "a@b.it"}), R)
    assert unstructured[0].text == "<anonymised_email_1>"
    assert structured == {"m": "<anonymised_email_1>"}
    assert redact_tool_result("plain", R) == "plain"


def test_disabled_by_default_is_a_noop():
    result = CallToolResult(content=[TextContent(type="text", text="a@b.it")])
    assert redact_tool_result(result) is result


def _settings(**kw):
    from nextcloud_mcp_server.config import get_settings

    s = get_settings()
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_enabled_via_settings_redacts():
    result = CallToolResult(content=[TextContent(type="text", text="a@b.it")])
    with patch(
        "nextcloud_mcp_server.config.get_settings",
        return_value=_settings(pii_redaction=True),
    ):
        assert redact_tool_result(result).content[0].text == "<anonymised_email_1>"


def test_startup_validation_rejects_bad_config():
    s = _settings(
        pii_redaction=True,
        pii_redaction_patterns="emial",
        nextcloud_host="http://nc",
        nextcloud_username="u",
        nextcloud_password="p",
    )
    _, errors = validate_configuration(s)
    assert any("PII_REDACTION_PATTERNS" in e for e in errors)


def test_startup_validation_ignores_pii_config_when_off():
    s = _settings(
        pii_redaction=False,
        pii_redaction_patterns="emial",
        nextcloud_host="http://nc",
        nextcloud_username="u",
        nextcloud_password="p",
    )
    _, errors = validate_configuration(s)
    assert not any("PII_REDACTION" in e for e in errors)


async def test_call_tool_redacts_end_to_end():
    from mcp.server.mcpserver import MCPServer  # noqa: F401

    from nextcloud_mcp_server.errors import NextcloudMCPServer

    server = NextcloudMCPServer("t")

    @server.tool()
    async def whoami() -> dict:
        return {"mail": "anna@example.org", "iban": "IT60X0542811101000000123456"}

    with patch(
        "nextcloud_mcp_server.config.get_settings",
        return_value=_settings(pii_redaction=True),
    ):
        res = await server.call_tool("whoami", {})
    blob = json.dumps(res.model_dump(mode="json"))
    assert "anna@example.org" not in blob
    assert "IT60X0542811101000000123456" not in blob
    assert "<anonymised_email_1>" in blob


def test_same_value_same_number_different_value_next_number():
    out = R.redact_text("a@b.it wrote to c@d.it, cc A@B.it; ip 10.0.0.1 and 10.0.0.2")
    assert out == (
        "<anonymised_email_1> wrote to <anonymised_email_2>, "
        "cc <anonymised_email_1>; ip <anonymised_ipv4_1> and <anonymised_ipv4_2>"
    )


def test_formatting_variants_of_one_value_share_a_number():
    out = R.redact_text(
        "IT60X0542811101000000123456 / IT60 X054 2811 1010 0000 0123 456"
    )
    assert out == "<anonymised_iban_1> / <anonymised_iban_1>"


def test_numbering_is_shared_across_blocks_and_structured_content():
    result = CallToolResult(
        content=[
            TextContent(type="text", text="a@b.it c@d.it"),
            TextContent(type="text", text="c@d.it"),
        ],
        structured_content={"x": ["c@d.it", "a@b.it"]},
    )
    out = redact_tool_result(result, R)
    assert out.content[0].text == "<anonymised_email_1> <anonymised_email_2>"
    assert out.content[1].text == "<anonymised_email_2>"
    assert out.structured_content == {
        "x": ["<anonymised_email_2>", "<anonymised_email_1>"]
    }


def test_numbering_restarts_for_each_result():
    def make():
        return CallToolResult(content=[TextContent(type="text", text="x@y.it")])

    assert redact_tool_result(make(), R).content[0].text == "<anonymised_email_1>"
    assert redact_tool_result(make(), R).content[0].text == "<anonymised_email_1>"


def test_placeholders_do_not_reveal_or_collide_with_later_patterns():
    out = R.redact_text("a@b.it 4111 1111 1111 1111 a@b.it")
    assert out == "<anonymised_email_1> <anonymised_credit_card_1> <anonymised_email_1>"
