"""Which pages a chunk comes from.

The chunkers work on words and do not keep character offsets, and the
embedding step may still split a chunk further. So the page range is worked
out at the end, over the chunks that are really written: every chunk is found
again in the word sequence of the document text and takes the pages of its
first and its last word.

Chunks overlap (``chunking.overlap``), so the search for a chunk starts just
after where the previous chunk started, not where it ended. A chunk that cannot be found
word for word (a chunker that adds a heading or a header line of its own) is
located by its first words in the text, after what was added in front, and by
its last words; if even that fails it gets no page range rather than a wrong
one.
"""

import bisect
import re

_WORD_RE = re.compile(r"\S+")
# How many leading (or trailing) words identify a chunk's position.
_ANCHOR_WORDS = 8
# How many words a chunker may put in front of a chunk (a heading, a header row).
_MAX_ADDED_WORDS = 24

PageRange = tuple[int, int]


def page_at(page_starts: list[int], offset: int) -> int:
    """The 1-based page an offset of the text lies on.

    Text before the first page marker (the document title) counts as page 1;
    of several pages starting at the same offset (empty pages), the last one.
    """
    return max(1, bisect.bisect_right(page_starts, offset))


def _find(words: list[str], needle: list[str], start: int, index: dict[str, list[int]]) -> int:
    """First position >= start where ``needle`` occurs in ``words``; -1 if none."""
    if not needle:
        return -1
    width = len(needle)
    positions = index.get(needle[0], [])
    for position in positions[bisect.bisect_left(positions, start) :]:
        if words[position : position + width] == needle:
            return position
    return -1


def _find_head(
    words: list[str], chunk_words: list[str], start: int, index: dict[str, list[int]]
) -> int:
    """Where a chunk begins in the text, skipping words a chunker put in front
    (a repeated heading or header line); -1 if no anchor is found."""
    for skip in range(min(len(chunk_words), _MAX_ADDED_WORDS + 1)):
        position = _find(words, chunk_words[skip : skip + _ANCHOR_WORDS], start, index)
        if position >= 0:
            return position
    return -1


def chunk_spans(text: str, chunks: list[str]) -> list[tuple[int, int] | None]:
    """Offsets in ``text`` of each chunk's first and last word; None where a
    chunk cannot be found again."""
    matches = list(_WORD_RE.finditer(text))
    words = [match.group() for match in matches]
    index: dict[str, list[int]] = {}
    for position, word in enumerate(words):
        index.setdefault(word, []).append(position)

    result: list[tuple[int, int] | None] = []
    cursor = 0
    for chunk in chunks:
        chunk_words = chunk.split()
        if not chunk_words:
            result.append(None)
            continue
        first = _find(words, chunk_words, cursor, index)
        if first >= 0:
            last = first + len(chunk_words) - 1
        else:
            first = _find_head(words, chunk_words, cursor, index)
            tail = chunk_words[-_ANCHOR_WORDS:]
            tail_at = _find(words, tail, first, index) if first >= 0 else -1
            if tail_at < 0:
                result.append(None)
                continue
            last = tail_at + len(tail) - 1
        result.append((matches[first].start(), matches[last].start()))
        # The next chunk starts after this one's start (overlap keeps it before
        # this one's end).
        cursor = first + 1
    return result


def page_ranges(text: str, page_starts: list[int], chunks: list[str]) -> list[PageRange | None]:
    """(first page, last page) per chunk, 1-based; None where it cannot be told.

    ``page_starts`` are the offsets in ``text`` at which pages begin, as the
    extractor reports them. Without any, every entry is None.
    """
    if not page_starts:
        return [None] * len(chunks)
    return [
        None if span is None else (page_at(page_starts, span[0]), page_at(page_starts, span[1]))
        for span in chunk_spans(text, chunks)
    ]
