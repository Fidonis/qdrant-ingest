"""Quality flags for extracted text: empty, scanned or garbled.

An empty or garbled extraction lowers answer quality without failing anything, so
it is easy to miss. The flags make it visible per document; they never change
what is indexed unless the job reviews flagged documents (``review: flagged``).

The garbling checks run only on prose formats. Spreadsheets, CSV and data files
are mostly numbers and symbols by nature and would be flagged for no reason.
"""

import re
from dataclasses import dataclass

from extract.router import ProcessedFile

# Formats Tika reads: every garbling check applies.
_PROSE_CLASSES = frozenset({"document", "web", "email", "image", "presentation", "unknown"})
# Read directly as UTF-8 with replacement characters, so a file in another
# encoding shows up here. Only the encoding checks apply: a log file or a README
# full of code has few letters and no fault.
_NATIVE_TEXT_CLASSES = frozenset({"markdown", "plaintext"})
# Below this many characters a ratio says little; a short note is not garbled.
_MIN_CHARS = 200
_REPLACEMENT_RATIO = 0.01
_CID_MIN = 5
_MOJIBAKE_RATIO = 0.005
_LETTER_RATIO = 0.5

_CID_RE = re.compile(r"\(cid:\d+\)")
# UTF-8 read as Latin-1/cp1252: "Ã¤" for "ä", "â€" for typographic quotes.
_MOJIBAKE_RE = re.compile(r"Ã[\u0080-¿]|â€|Â[ -¿]")


@dataclass(frozen=True)
class Quality:
    flags: list[str]
    detail: str | None = None


GOOD = Quality(flags=[])


def _garbled_reasons(text: str, *, encoding_only: bool = False) -> list[str]:
    visible = [char for char in text if not char.isspace()]
    if len(visible) < _MIN_CHARS:
        return []
    reasons: list[str] = []
    replacement = text.count("�") / len(visible)
    if replacement > _REPLACEMENT_RATIO:
        reasons.append(f"{replacement:.0%} replacement characters")
    mojibake = len(_MOJIBAKE_RE.findall(text)) / len(visible)
    if mojibake > _MOJIBAKE_RATIO:
        reasons.append("wrongly decoded characters (UTF-8 read as Latin-1)")
    if encoding_only:
        return reasons
    cids = len(_CID_RE.findall(text))
    if cids >= _CID_MIN:
        reasons.append(f"{cids} glyphs without a character mapping (cid)")
    letters = sum(1 for char in visible if char.isalpha())
    if letters / len(visible) < _LETTER_RATIO:
        reasons.append(f"only {letters / len(visible):.0%} letters")
    return reasons


def assess(processed: ProcessedFile) -> Quality:
    """The flags of one processed file: ``empty``, ``scanned`` or ``garbled``."""
    if processed.status == "no_text":
        text = processed.text.strip()
        media_type = (processed.media_type or "").lower()
        if processed.format_class == "document" and "pdf" in media_type:
            # A scan without text recognition has no text at all or a page number.
            return Quality(
                ["scanned"],
                f"{len(text)} characters of text; likely a scan without text recognition",
            )
        return Quality(["empty"], "no extractable text")
    if processed.status != "ok":
        return GOOD
    if processed.format_class in _NATIVE_TEXT_CLASSES:
        reasons = _garbled_reasons(processed.text, encoding_only=True)
    elif processed.format_class in _PROSE_CLASSES:
        reasons = _garbled_reasons(processed.text)
    else:
        return GOOD
    if reasons:
        return Quality(["garbled"], "; ".join(reasons))
    return GOOD
