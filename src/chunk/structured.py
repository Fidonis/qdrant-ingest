"""Chunking of converted documents: markdown with tables, from docling-serve.

The heading-aware markdown chunker joins an oversized section into one line of
words. That is fine for prose, but a converted spreadsheet or a long table
would lose its rows and its header. This chunker keeps the structure:

- sections start at headings, as in the markdown chunker, and every chunk of a
  section repeats its heading;
- inside a section, blocks (paragraphs, lists, tables) are packed up to the
  word budget without breaking a block;
- a table larger than the budget is cut into groups of whole rows, one row per
  line, and every group repeats the table's header and separator lines;
- a paragraph larger than the budget falls back to a word window.

It is used only for text that docling-serve produced, so native markdown keeps
its chunks and existing documents are not re-embedded.
"""

import re

_HEADING_SPLIT_RE = re.compile(r"(?m)^(?=#{1,6} )")
_BLOCK_SPLIT_RE = re.compile(r"\n\s*\n")
# docling-serve writes the separator with a single dash per cell: "| - | - |".
_SEPARATOR_RE = re.compile(r"^\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")


def _words(text: str) -> int:
    return len(text.split())


def _is_table(block: str) -> bool:
    lines = block.splitlines()
    return len(lines) >= 2 and all(line.lstrip().startswith("|") for line in lines)


def _table_chunks(table: str, budget: int) -> list[str]:
    """Row groups of a markdown table, each with the header lines in front."""
    lines = table.splitlines()
    if len(lines) >= 2 and _SEPARATOR_RE.match(lines[1].strip()):
        header, rows = lines[:2], lines[2:]
    else:
        header, rows = [], lines
    header_words = _words("\n".join(header))
    room = max(1, budget - header_words)

    groups: list[list[str]] = []
    current: list[str] = []
    current_words = 0
    for row in rows:
        row_words = _words(row)
        if current and current_words + row_words > room:
            groups.append(current)
            current, current_words = [], 0
        current.append(row)
        current_words += row_words
    if current or not groups:
        groups.append(current)
    return ["\n".join(header + group) for group in groups]


def _word_window(text: str, words: int, overlap: int) -> list[str]:
    tokens = text.split()
    step = max(1, words - overlap)
    return [
        " ".join(tokens[i : i + words])
        for i in range(0, len(tokens), step)
        if tokens[i : i + words]
    ]


def _section_chunks(section: str, words: int, overlap: int) -> list[str]:
    first_line, _, body = section.partition("\n")
    if first_line.startswith("#"):
        heading, body = first_line.strip(), body.strip()
    else:
        heading, body = "", section
    budget = max(1, words - _words(heading))

    pieces: list[str] = []  # parts that fit the budget, in order
    for block in (b.strip() for b in _BLOCK_SPLIT_RE.split(body)):
        if not block:
            continue
        if _words(block) <= budget:
            pieces.append(block)
        elif _is_table(block):
            pieces.extend(_table_chunks(block, budget))
        else:
            pieces.extend(_word_window(block, budget, min(overlap, budget - 1)))

    chunks: list[str] = []
    current: list[str] = []
    current_words = 0

    def flush() -> None:
        nonlocal current, current_words
        if current:
            content = "\n\n".join(current)
            chunks.append(f"{heading}\n\n{content}" if heading else content)
            current, current_words = [], 0

    for piece in pieces:
        piece_words = _words(piece)
        if current and current_words + piece_words > budget:
            flush()
        current.append(piece)
        current_words += piece_words
    flush()
    if not chunks and heading:
        chunks.append(heading)
    return chunks


def chunk_structured_markdown(text: str, words: int, overlap: int) -> list[str]:
    """Split converted markdown into chunks of at most ``words`` words (a single
    table row or a single word may exceed it; the character cap handles that)."""
    chunks: list[str] = []
    for section in (s.strip() for s in _HEADING_SPLIT_RE.split(text)):
        if not section:
            continue
        if _words(section) <= words:
            chunks.append(section)
        else:
            chunks.extend(_section_chunks(section, words, overlap))
    return chunks
