"""Keyword tokens for the Lance store's full-text column (ADR-047).

The keyword column holds each term id of a chunk's BM25 sparse vector as a
whitespace-separated token, repeated by its count in the chunk. The counts
are not in the protocol: they are recovered from the sparse vector's weights
with the encoder's ``k``, ``b`` and ``avg_len``.

FastEmbed's BM25 weight of a term with count ``c`` in a chunk of ``|d|``
tokens is ``v = c(k+1) / (c + k(1 - b + b|d|/avg_len))``. Solving for ``c``
with ``sum(c) = |d|`` gives ``S = sum(v/(k+1-v))``,
``K = k(1-b) / (1 - k*b*S/avg_len)`` and ``c = v*K/(k+1-v)``.

When two words hash to the same term id, FastEmbed keeps only the last
one's weight, so ``sum(c) < |d|`` and every recovered count is slightly off.
Counts are therefore rounded to the nearest whole number with a minimum of 1;
the write never fails because of it.

This module is the only place that knows the method, so a later change of
the keyword encoding replaces it alone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from nextcloud_mcp_server.vector.store.types import SparseVector

logger = logging.getLogger(__name__)

# How far a recovered count may sit from a whole number before it is logged.
_WHOLE_NUMBER_SLACK = 0.05


@dataclass(frozen=True)
class Bm25Params:
    """The encoder settings count recovery needs."""

    k: float
    b: float
    avg_len: float


class Bm25ParamsUnavailable(RuntimeError):
    """The BM25 encoder's ``k``, ``b`` or ``avg_len`` cannot be read."""


def bm25_params_of(provider: Any) -> Bm25Params:
    """Read ``k``, ``b`` and ``avg_len`` from the configured BM25 provider.

    In FastEmbed 0.10 they sit on the inner ``Bm25`` model
    (``provider.model.model``). Never falls back to FastEmbed's defaults.
    """
    model = getattr(getattr(provider, "model", None), "model", None)
    values = {}
    for name in ("k", "b", "avg_len"):
        value = getattr(model, name, None)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise Bm25ParamsUnavailable(
                f"The BM25 encoder's {name!r} cannot be read; the Lance store "
                "needs k, b and avg_len to build its keyword column"
            )
        values[name] = float(value)
    return Bm25Params(**values)


def recover_counts(sparse: SparseVector, params: Bm25Params) -> list[int]:
    """Each term's count in the chunk, rounded, at least 1 (parallel to
    ``sparse.indices``)."""
    if not sparse.indices:
        return []
    k, b, avg_len = params.k, params.b, params.avg_len
    ratios = [v / (k + 1 - v) if (k + 1 - v) > 0 else 0.0 for v in sparse.values]
    denominator = 1 - k * b * sum(ratios) / avg_len
    if denominator <= 0:
        # Not a weight the formula can come from: keep one token per term.
        logger.debug("BM25 count recovery: weights outside the formula's range")
        return [1] * len(sparse.indices)
    big_k = k * (1 - b) / denominator
    counts: list[int] = []
    off = False
    for ratio in ratios:
        raw = ratio * big_k
        rounded = max(1, round(raw))
        if abs(raw - round(raw)) > _WHOLE_NUMBER_SLACK:
            off = True
        counts.append(rounded)
    if off:
        # Holds no text and no term ids (a hash collision is the usual cause).
        logger.debug("BM25 count recovery: some counts were not whole numbers")
    return counts


def keyword_tokens(sparse: SparseVector | None, params: Bm25Params) -> str:
    """The keyword column (or query) text of a sparse vector."""
    if sparse is None or not sparse.indices:
        return ""
    counts = recover_counts(sparse, params)
    return " ".join(
        " ".join([f"t{index}"] * count)
        for index, count in zip(sparse.indices, counts, strict=True)
    )


__all__ = [
    "Bm25Params",
    "Bm25ParamsUnavailable",
    "bm25_params_of",
    "keyword_tokens",
    "recover_counts",
]
