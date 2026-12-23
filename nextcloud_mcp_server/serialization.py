"""Compact JSON for tool results that a tool serialises itself (GH #1395).

The consumer is a language model with a bounded context window, so whitespace
and ``\\uXXXX`` escapes are pure cost. mcp 2.4+ already writes the results it
serialises this way; a string a tool built itself is passed through as is.
"""

import json
from typing import Any


def compact_json_dumps(data: Any) -> str:
    """Serialise ``data`` as JSON with nothing spent on presentation.

    Both settings matter and are easy to half-apply, which is why they live
    together here rather than as arguments at each call site: the default
    separators ``(", ", ": ")`` spend two tokens per field on filler, and the
    default ``ensure_ascii=True`` re-escapes non-ASCII to ``\\uXXXX``, which
    costs *more* than the whitespace this saves.
    """
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)
