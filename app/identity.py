"""Canonical internal identifiers shared by database, ingestion, and suppression."""

import unicodedata


_DEFAULT_IGNORABLE_RANGES = (
    (0x034F, 0x034F),   # COMBINING GRAPHEME JOINER
    (0x115F, 0x1160),   # Hangul fillers
    (0x17B4, 0x17B5),   # Khmer inherent vowel controls
    (0x180B, 0x180F),   # Mongolian variation selectors and controls
    (0x3164, 0x3164),   # Hangul filler
    (0xFE00, 0xFE0F),   # Variation selectors
    (0xFFA0, 0xFFA0),   # Halfwidth Hangul filler
    (0xFFF0, 0xFFF8),   # Reserved noncharacters
    (0x1BCA0, 0x1BCA3), # Shorthand format controls
    (0x1D173, 0x1D17A),# Musical format controls
    (0xE0000, 0xE0FFF),# Tags and supplementary variation selectors
)


def _unsupported_identifier_character(character: str) -> bool:
    codepoint = ord(character)
    category = unicodedata.category(character)
    return (
        category.startswith("C")
        or category in {"Zl", "Zp"}
        or (category == "Zs" and codepoint != 0x20)
        or any(start <= codepoint <= end for start, end in _DEFAULT_IGNORABLE_RANGES)
    )


def is_valid_identifier_text(value: object, maximum: int = 256) -> bool:
    """Validate an already-normalized conversation ID or canonical AWB."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= maximum
        and value == value.strip()
        and all(
            not character.isspace() and not _unsupported_identifier_character(character)
            for character in value
        )
    )


def canonical_awb(value: str) -> str:
    """Trim, NFC-normalize, and casefold an AWB without changing display data."""
    if not isinstance(value, str):
        raise ValueError("AWB must be text")
    # Reject invisible/control characters before trimming or casefolding so an
    # invalid input cannot normalize into a valid-looking shipment identifier.
    if any(_unsupported_identifier_character(character) for character in value):
        raise ValueError("AWB contains unsupported Unicode characters")
    canonical = unicodedata.normalize("NFC", value.strip())
    canonical = unicodedata.normalize("NFC", canonical.casefold())
    if not canonical:
        raise ValueError("AWB must not be empty")
    if any(_unsupported_identifier_character(character) for character in canonical):
        raise ValueError("AWB normalization produced unsupported Unicode characters")
    return canonical
