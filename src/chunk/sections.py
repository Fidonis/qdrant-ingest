"""The heading path a chunk stands under, for text that carries markdown headings.

Worked out over the finished chunks, like the pages (chunk.pages): it changes
no chunk and no vector, so documents indexed before keep their points and gain
the field when they change or at the next ``full`` run.
"""

import bisect
import re

from chunk.pages import chunk_spans

# Nothing but the marker: a pattern that also trims the end of the line takes
# minutes on the long lines a broken conversion produces.
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*)$")
_FENCE_RE = re.compile(r"^ {0,3}(```+|~~~+)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_SEPARATOR = " > "
_MAX_TITLE = 160
# The part of a heading line a title is made of.
_MAX_RAW = 1000


def _title(raw: str) -> str:
    body = raw.strip(" \t")
    # A closing run of # stands apart from the title; the one of "C#" does not.
    open_end = body.rstrip("#")
    if not open_end or open_end[-1] in " \t":
        body = open_end.rstrip(" \t")
    text = _LINK_RE.sub(r"\1", body[:_MAX_RAW])
    text = " ".join(re.sub(r"[*`]+", "", text).split())
    return text if len(text) <= _MAX_TITLE else text[: _MAX_TITLE - 1].rstrip() + "…"


def heading_paths(text: str) -> list[tuple[int, str]]:
    """(offset, path) for every heading; the path names the headings above it.

    Lines inside a fenced code block are no headings: a shell comment starts
    with ``#`` as well.
    """
    found: list[tuple[int, str]] = []
    stack: list[tuple[int, str]] = []
    fence: str | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        mark = _FENCE_RE.match(content)
        if mark is not None:
            if fence is None:
                fence = mark.group(1)
            elif mark.group(1).startswith(fence):
                fence = None
        elif fence is None and (heading := _HEADING_RE.match(content)) is not None:
            title = _title(heading.group(2))
            if title:
                level = len(heading.group(1))
                stack = [entry for entry in stack if entry[0] < level]
                stack.append((level, title))
                found.append((offset, _SEPARATOR.join(name for _, name in stack)))
        offset += len(line)
    return found


def section_paths(text: str, chunks: list[str]) -> list[str | None]:
    """The heading path at the start of each chunk; None before the first heading
    and for a chunk that cannot be found in the text again."""
    headings = heading_paths(text)
    if not headings:
        return [None] * len(chunks)
    offsets = [offset for offset, _ in headings]
    result: list[str | None] = []
    for span in chunk_spans(text, chunks):
        at = bisect.bisect_right(offsets, span[0]) if span is not None else 0
        result.append(headings[at - 1][1] if at else None)
    return result
