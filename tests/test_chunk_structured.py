"""Chunking of converted markdown: tables keep their rows and header."""

from chunk.structured import chunk_structured_markdown

HEADER = "| name | amount | note |\n|---|---|---|"


def _table(rows: int) -> str:
    lines = [HEADER] + [f"| item {i} | {i} | some words here |" for i in range(rows)]
    return "\n".join(lines)


def test_small_document_is_one_chunk() -> None:
    text = "# Offer\n\nShort intro.\n\n" + _table(3)
    assert chunk_structured_markdown(text, 120, 20) == [text]


def test_long_table_is_cut_into_row_groups_with_the_header() -> None:
    text = "# Prices\n\n" + _table(100)
    chunks = chunk_structured_markdown(text, 120, 20)
    assert len(chunks) > 1
    rows_seen = []
    for chunk in chunks:
        lines = chunk.splitlines()
        assert lines[0] == "# Prices"
        assert "\n".join(lines[2:4]) == HEADER
        body = lines[4:]
        assert body and all(line.startswith("| item ") for line in body)
        assert len(chunk.split()) <= 120 + 1  # the budget holds per chunk
        rows_seen.extend(body)
    assert len(rows_seen) == 100  # every row once, none lost, none doubled


def test_paragraphs_and_tables_are_packed_without_breaking_blocks() -> None:
    para = "Intro " * 30
    text = "# Section\n\n" + para.strip() + "\n\n" + _table(4) + "\n\n" + para.strip()
    chunks = chunk_structured_markdown(text, 80, 10)
    assert all(chunk.startswith("# Section") for chunk in chunks)
    assert any(HEADER in chunk for chunk in chunks)
    table_chunk = next(chunk for chunk in chunks if HEADER in chunk)
    assert table_chunk.count("| item ") == 4


def test_long_paragraph_falls_back_to_a_word_window() -> None:
    text = "# Notes\n\n" + " ".join(f"w{i}" for i in range(300))
    chunks = chunk_structured_markdown(text, 100, 10)
    assert len(chunks) >= 3
    assert all(chunk.startswith("# Notes\n\n") for chunk in chunks)


def test_table_without_separator_still_groups_rows() -> None:
    rows = "\n".join(f"| a{i} | b{i} |" for i in range(200))
    chunks = chunk_structured_markdown(rows, 50, 5)
    assert len(chunks) > 1
    assert sum(chunk.count("| a") for chunk in chunks) == 200


def test_docling_single_dash_separator_is_a_header() -> None:
    header = "| Position | Menge |\n| - | - |"
    rows = "\n".join(f"| Leistung {i} | {i} |" for i in range(80))
    chunks = chunk_structured_markdown(header + "\n" + rows, 60, 10)
    assert len(chunks) > 1
    assert all(chunk.startswith(header + "\n| Leistung ") for chunk in chunks)
    assert sum(chunk.count("| Leistung ") for chunk in chunks) == 80
