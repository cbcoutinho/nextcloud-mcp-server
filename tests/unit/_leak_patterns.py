"""Shared leak detectors for the tenant-data-in-logs tests (Deck card #2362).

``FILE_NAME_TOKEN`` is the contract's file-name token (C1): what the logs must
never hold. The C5 placeholder (``ext=pdf``) and the C6 rendering never match.
"""

import re

FILE_NAME_TOKEN = re.compile(
    r"(?i)[^\s\"'/=]+\.(pdf|docx?|xlsx?|pptx?|od[tsp]|rtf|md|txt|csv|jpe?g|png"
    r"|heic|gif|tiff?|eml|msg|zip)\b"
)


def assert_no_leak(text: str, *secrets: str) -> None:
    """Fail when ``text`` holds a C1 match or any of ``secrets``."""
    match = FILE_NAME_TOKEN.search(text)
    assert match is None, f"file-name token {match.group(0)!r} in {text!r}"
    for secret in secrets:
        assert secret not in text, f"{secret!r} leaked into {text!r}"
