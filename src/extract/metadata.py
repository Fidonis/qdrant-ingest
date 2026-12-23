"""Document properties from Tika metadata: when a document was made, and by whom.

Written to the payload only for jobs that ask for them (``document_metadata``).
The date is the creation date the file itself records (for a mail: when it was
sent), not the modification time of the file, which is ``file_mtime`` already.
"""

from datetime import UTC, datetime
from typing import Any

# First match wins. Tika 3.x and 4.x both use these names for the document's own
# properties; only Tika's internal keys moved to the `tk:` prefix.
_DATE_KEYS = ("dcterms:created", "meta:creation-date", "Creation-Date", "created", "date")
_AUTHOR_KEYS = ("Message-From", "dc:creator", "meta:author", "Author", "creator")
_MAX_AUTHOR = 200


def _first(metadata: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, list):
            value = next((item for item in value if isinstance(item, str) and item.strip()), None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def normalize_date(value: str) -> str | None:
    """An RFC 3339 instant in UTC, or None for a value that is no date.

    A date without a time is midnight UTC; a time without an offset counts as UTC.
    """
    raw = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def document_properties(metadata: dict[str, Any]) -> dict[str, str]:
    """``{"date": ..., "author": ...}`` with the properties that are present."""
    found: dict[str, str] = {}
    raw_date = _first(metadata, _DATE_KEYS)
    date = normalize_date(raw_date) if raw_date else None
    if date:
        found["date"] = date
    author = _first(metadata, _AUTHOR_KEYS)
    if author:
        found["author"] = " ".join(author.split())[:_MAX_AUTHOR]
    return found
