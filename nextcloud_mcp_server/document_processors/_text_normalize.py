"""Length-preserving normalisation of zero-width characters in extracted text.

Some born-digital PDFs separate words with U+200B ZERO WIDTH SPACE instead of
U+0020 in their text layer. Python's ``str.isspace()`` and ``\\S+`` do not treat
U+200B as whitespace, so the text reads as a few very long "words": the tier-0
classifier scores it as a junk layer and routes a clean PDF to OCR, and the
stored chunk text and dense embeddings carry glued words.
"""

# U+200B ZERO WIDTH SPACE -> U+0020 SPACE: one character in, one character out.
_ZERO_WIDTH_TRANSLATION = str.maketrans({"\u200b": " "})


def normalize_zero_width(text: str) -> str:
    """Replace U+200B ZERO WIDTH SPACE with U+0020 SPACE in ``text``.

    The mapping is strictly length-preserving: ``len(out) == len(text)`` and
    every other character keeps its offset. That is the offset contract: the
    extractors compute ``page_boundaries`` from page lengths, and chunk offsets
    and ``search/pdf_highlighter`` slices index into the same character space,
    so no offset needs adjusting after this call.

    Only U+200B changes; it is a word separator.

    Left unchanged on purpose:

    * U+200C ZERO WIDTH NON-JOINER and U+200D ZERO WIDTH JOINER carry meaning
      in some scripts and in emoji sequences, and never separate words.
    * U+2060 WORD JOINER and U+FEFF ZERO WIDTH NO-BREAK SPACE (BOM) mean "do
      not break here", so they are not separators. Removing them would also
      break the length invariant. The classifier ignores them (and the
      joiners) when scoring only; see ``classifier._text_quality``.
    """
    return text.translate(_ZERO_WIDTH_TRANSLATION)
