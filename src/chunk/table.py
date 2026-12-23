"""Row-aware chunking of tables (CSV/TSV read directly, spreadsheets from Tika).

The default sheet chunker groups a fixed number of raw rows under the first line
of a block. This module is what ``chunking.table`` switches on instead:

- the header row is detected (title lines above it are kept as a caption),
- the retrieval unit is one row, one group of rows sharing a key column, or one
  sheet, and
- every chunk carries what it needs to be answered on its own: the sheet name,
  the caption and the header, a single row as ``column: value`` lines.

Each chunk comes with a few payload fields (sheet, row number, group key) so a
consumer can filter on them. Every unit stays a chunk of the same document: the
file keeps one ``source``, one state row and one set of rights.
"""

import csv
import io
import re
from dataclasses import dataclass, field
from typing import Literal

HeaderMode = Literal["auto", "first_row", "none"]
TableUnit = Literal["row", "group", "sheet"]

# How far down a sheet the header is looked for: title lines, a date and a blank
# line above the real header are common, more than a handful are not.
_HEADER_SCAN_ROWS = 10
_DELIMITERS = (",", ";", "\t", "|")
_NUMBERISH = re.compile(r"^[\s+\-−]?[\d.,'\s]*\d[\d.,'\s]*%?[\s€$£]*$")
_BLOCK_SPLIT_RE = re.compile(r"\n\s*\n")
_EMPTY_GROUP = "(empty)"


@dataclass
class Table:
    """One sheet: its name and its rows, every row a list of cell strings."""

    name: str | None
    rows: list[list[str]]


@dataclass
class TableChunk:
    text: str
    payload: dict[str, object] = field(default_factory=dict)


# ── parsing ──────────────────────────────────────────────────────────────────


def _sniff_delimiter(lines: list[str], suffix: str) -> str:
    if suffix == ".tsv":
        return "\t"
    sample = lines[:20]
    best, best_score = ",", -1
    for delimiter in _DELIMITERS:
        counts = [line.count(delimiter) for line in sample]
        present = [count for count in counts if count > 0]
        if not present:
            continue
        # A delimiter that splits most lines into the same number of cells wins.
        mode = max(set(present), key=present.count)
        score = present.count(mode) * 1000 + mode
        if score > best_score:
            best, best_score = delimiter, score
    return best


def parse_delimited(text: str, suffix: str = ".csv") -> list[Table]:
    """A CSV or TSV file as one table; quoted cells may hold delimiters and line breaks."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    delimiter = _sniff_delimiter(lines, suffix)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [[cell.strip() for cell in row] for row in reader if any(c.strip() for c in row)]
    return [Table(name=None, rows=rows)] if rows else []


def _looks_like_row(line: str) -> bool:
    return "\t" in line


def parse_tika_sheets(text: str) -> list[Table]:
    """Spreadsheet text as Tika renders it: a sheet name line, then tab-separated rows.

    A block of rows without a name line continues the sheet before it: an empty row
    inside a sheet must not start a new one.
    """
    tables: list[Table] = []
    for block in _BLOCK_SPLIT_RE.split(text):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        name: str | None = None
        if not _looks_like_row(lines[0]) and (len(lines) == 1 or _looks_like_row(lines[1])):
            name = lines[0].strip()
            lines = lines[1:]
        rows = [line.split("\t") for line in lines]
        # Tika starts every row with a tab; that leading empty cell is no column.
        if rows and all(row and row[0] == "" for row in rows):
            rows = [row[1:] for row in rows]
        rows = [[cell.strip() for cell in row] for row in rows]
        if name is None and tables:
            tables[-1].rows.extend(rows)
        elif rows or name:
            tables.append(Table(name=name, rows=rows))
    return [table for table in tables if table.rows]


# ── header detection ─────────────────────────────────────────────────────────


def _filled(row: list[str]) -> list[str]:
    return [cell for cell in row if cell]


def _is_label(cell: str) -> bool:
    return not _NUMBERISH.match(cell)


def find_header(rows: list[list[str]], mode: HeaderMode) -> int | None:
    """Index of the header row, or None when the table has none.

    ``auto`` takes the first row among the top rows that is about as wide as the
    table, consists of labels rather than numbers, and has data below it. Narrower
    rows above it (a title, a date) become the caption.
    """
    if not rows or mode == "none":
        return None
    if mode == "first_row":
        return 0
    width = max(len(_filled(row)) for row in rows[: _HEADER_SCAN_ROWS * 5])
    if width < 2:
        return None
    for index, row in enumerate(rows[:_HEADER_SCAN_ROWS]):
        cells = _filled(row)
        if index + 1 >= len(rows):
            break
        if len(cells) < max(2, int(width * 0.6 + 0.5)):
            continue
        labels = sum(1 for cell in cells if _is_label(cell))
        if labels * 2 > len(cells) and len(set(cells)) == len(cells):
            return index
    return None


# ── rendering ────────────────────────────────────────────────────────────────


def _column_names(header: list[str] | None, width: int) -> list[str]:
    names = list(header or [])
    names += [""] * (width - len(names))
    return [name or f"column {index + 1}" for index, name in enumerate(names)]


def _render_record(names: list[str], row: list[str]) -> list[str]:
    return [f"{names[index]}: {cell}" for index, cell in enumerate(row) if cell]


def _render_line(row: list[str]) -> str:
    return " | ".join(row)


def _context(table: Table, caption: list[str]) -> list[str]:
    lines = [f"sheet: {table.name}"] if table.name else []
    lines.extend(caption)
    return lines


def _split_by_words(
    head: list[str], body: list[str], words: int
) -> list[list[str]]:
    """Body lines in pieces of at most ``words`` words, the head repeated on each."""
    head_words = sum(len(line.split()) for line in head)
    budget = max(1, words - head_words)
    pieces: list[list[str]] = []
    current: list[str] = []
    used = 0
    for line in body:
        size = len(line.split())
        if current and used + size > budget:
            pieces.append(current)
            current, used = [], 0
        current.append(line)
        used += size
    if current or not pieces:
        pieces.append(current)
    return pieces


def chunk_table(
    table: Table,
    *,
    unit: TableUnit,
    header_mode: HeaderMode,
    group_by: str | None,
    words: int,
) -> list[TableChunk]:
    rows = table.rows
    header_index = find_header(rows, header_mode)
    if header_index is None:
        caption: list[str] = []
        header: list[str] | None = None
        data = rows
    else:
        caption = [" ".join(_filled(row)) for row in rows[:header_index] if _filled(row)]
        header = rows[header_index]
        data = rows[header_index + 1 :]
    width = max([len(header or [])] + [len(row) for row in data] + [0])
    names = _column_names(header, width)
    context = _context(table, caption)
    base: dict[str, object] = {"table_sheet": table.name} if table.name else {}

    if not data:
        if not header:
            return []
        return [TableChunk("\n".join([*context, _render_line(header)]), dict(base))]

    if unit == "row":
        chunks = []
        for number, row in enumerate(data, start=1):
            record = _render_record(names, row)
            if not record:
                continue
            chunks.append(
                TableChunk("\n".join([*context, *record]), {**base, "table_row": number})
            )
        return chunks

    head = [*context, *([_render_line(names)] if header else [])]
    if unit == "group":
        column = _group_column(header, group_by)
        if column is not None:
            groups: dict[str, list[str]] = {}
            for row in data:
                key = row[column].strip() if column < len(row) else ""
                groups.setdefault(key or _EMPTY_GROUP, []).append(_render_line(row))
            chunks = []
            for key, lines in groups.items():
                group_head = [*head, f"{names[column]}: {key}"]
                for piece in _split_by_words(group_head, lines, words):
                    chunks.append(
                        TableChunk("\n".join([*group_head, *piece]), {**base, "table_group": key})
                    )
            return chunks
        # Without the key column (no header, or a sheet that lacks it) the sheet is
        # the group: every row still reaches the index, with the header.

    lines = [_render_line(row) for row in data]
    return [
        TableChunk("\n".join([*head, *piece]), dict(base))
        for piece in _split_by_words(head, lines, words)
    ]


def _group_column(header: list[str] | None, group_by: str | None) -> int | None:
    if not header or not group_by:
        return None
    wanted = group_by.strip().casefold()
    for index, name in enumerate(header):
        if name.strip().casefold() == wanted:
            return index
    return None


def chunk_tables(
    tables: list[Table],
    *,
    unit: TableUnit,
    header_mode: HeaderMode,
    group_by: str | None,
    words: int,
) -> list[TableChunk]:
    chunks: list[TableChunk] = []
    for table in tables:
        chunks.extend(
            chunk_table(
                table, unit=unit, header_mode=header_mode, group_by=group_by, words=words
            )
        )
    return chunks
