"""Sparse vectors for hybrid collections.

Dense vectors find what a text is about and miss exact terms: article numbers,
names, codes. A hybrid collection therefore holds a second, sparse vector per
chunk, ``text-sparse``, with one entry per term.

The terms are not computed here. Every chunk is handed to Qdrant as a
``Document`` for its built-in ``qdrant/bm25`` model, with the default options,
and Qdrant tokenises it and computes the term frequencies on the server; the
collection declares the IDF modifier, so Qdrant weighs every term by its
inverse document frequency at query time. A search side builds its queries the
same way (a ``Document`` with ``qdrant/bm25``), so documents and queries are
always tokenised by one and the same implementation.

The built-in model needs Qdrant 1.15.3 or later; older servers answer every
such request with an error, so a hybrid collection is refused on them before
anything is written.
"""

SPARSE_VECTOR_NAME = "text-sparse"
SPARSE_MODEL = "qdrant/bm25"
MIN_QDRANT_VERSION = (1, 15, 3)


def parse_version(version: str) -> tuple[int, ...]:
    """``"1.20.3"`` -> ``(1, 20, 3)``; trailing labels such as ``-dev`` are ignored."""
    parts: list[int] = []
    for piece in version.strip().lstrip("v").split("."):
        digits = ""
        for char in piece:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def supports_bm25(version: str) -> bool:
    return parse_version(version) >= MIN_QDRANT_VERSION
