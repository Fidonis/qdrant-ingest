"""Apply ``chunking.table`` to a processed spreadsheet or CSV file.

Runs after extraction, on the text the extractor produced, and replaces the row
groups of the default sheet chunker with row-aware chunks (see chunk.table).
"""

import dataclasses
from pathlib import Path

from catalog.schema import ChunkingConfig
from chunk.cap import split_text
from chunk.table import chunk_tables, parse_delimited, parse_tika_sheets
from extract.router import ProcessedFile, classify

_TABLE_CLASSES = frozenset({"spreadsheet_text", "spreadsheet_tika"})


def is_table_file(rel_path: str) -> bool:
    """Whether a file is chunked as a table, by its extension."""
    return classify(rel_path) in _TABLE_CLASSES


def apply_table_options(
    processed: ProcessedFile, rel_path: str, chunking: ChunkingConfig
) -> ProcessedFile:
    """The file re-chunked by table rows, or unchanged when the option does not apply.

    Applies to spreadsheet and CSV/TSV files whose strategy is ``auto`` or
    ``sheet_rows``; an explicit other strategy keeps its own chunker. A sheet
    converted by docling is markdown, which its own chunker already cuts into row
    groups with the header, so it stays as it is. ``chunking.max_chars`` caps the
    row chunks too; each piece of a split chunk keeps that chunk's fields.
    """
    table = chunking.table
    if (
        table is None
        or processed.status != "ok"
        or processed.extraction == "docling"
        or processed.format_class not in _TABLE_CLASSES
        or chunking.strategy not in ("auto", "sheet_rows")
    ):
        return processed
    if processed.format_class == "spreadsheet_text":
        tables = parse_delimited(processed.text, Path(rel_path).suffix.lower())
    else:
        tables = parse_tika_sheets(processed.text)
    chunks = chunk_tables(
        tables,
        unit=table.unit,
        header_mode=table.header,
        group_by=table.group_by,
        words=chunking.words,
    )
    if not chunks:
        return processed
    texts: list[str] = []
    payloads: list[dict[str, object]] = []
    for chunk in chunks:
        pieces = (
            split_text(chunk.text, chunking.max_chars)
            if chunking.max_chars is not None and len(chunk.text) > chunking.max_chars
            else [chunk.text]
        )
        texts.extend(pieces)
        payloads.extend(dict(chunk.payload) for _ in pieces)
    return dataclasses.replace(processed, chunks=texts, chunk_payloads=payloads)
