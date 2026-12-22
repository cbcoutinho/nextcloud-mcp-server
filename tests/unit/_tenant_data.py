"""Shared fixtures for the tenant-data-in-telemetry tests (Deck card #2362).

``FILE_NAME_TOKEN`` is contract C1: the regex the tenant-log alert uses to spot
a file name in a log line. The tests assert that nothing the app emits matches
it, and that the placeholders the app emits instead (``ext=pdf``,
``'<N chars>'``) never do.

Every value here is invented.
"""

from tests.unit._leak_patterns import FILE_NAME_TOKEN

__all__ = ["FILE_NAME_TOKEN", "assert_no_leak"]

INVENTED_USER = "invented-user-7"
INVENTED_FOLDER = "Invented Folder"
INVENTED_FILE = "Quarterly report - long title.pdf"
INVENTED_PATH = f"/{INVENTED_FOLDER}/Sub Folder/{INVENTED_FILE}"

# Fragments that must never appear in any emitted value.
LEAK_FRAGMENTS = (INVENTED_USER, INVENTED_FOLDER, "Quarterly report", "Sub Folder")


def assert_no_leak(text: str, *extra: str) -> None:
    """``text`` holds none of the invented values and no C1 match."""
    for fragment in (*LEAK_FRAGMENTS, *extra):
        assert fragment not in text, f"{fragment!r} leaked into {text!r}"
    match = FILE_NAME_TOKEN.search(text)
    assert match is None, f"file-name token {match.group(0)!r} in {text!r}"
