"""Unit tests for the human-readable byte-size helper."""

import pytest

from nextcloud_mcp_server.utils.sizes import format_bytes

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0 B"),
        (1, "1 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (1536, "1.5 KiB"),
        (1024**2, "1.0 MiB"),
        (int(1.5 * 1024**3), "1.5 GiB"),
        (1024**4, "1.0 TiB"),
        # Rounds up to 1024.0 KiB, so it steps to the next unit instead.
        (1024**2 - 1, "1.0 MiB"),
        (1024**7, "1024.0 EiB"),
    ],
)
def test_format_bytes(value, expected):
    assert format_bytes(value) == expected


def test_negative_is_refused():
    with pytest.raises(ValueError):
        format_bytes(-1)
