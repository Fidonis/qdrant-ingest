"""Row-aware table chunking: parsing, header detection and the three units."""

from chunk.table import (
    Table,
    chunk_table,
    chunk_tables,
    find_header,
    parse_delimited,
    parse_tika_sheets,
)

PRICE_LIST = (
    "Price list 2026\n"
    "valid from 1 January\n"
    "\n"
    "Article;Name;Group;Price\n"
    "A-100;Hex bolt M8;Bolts;0,40\n"
    "A-101;Hex bolt M10;Bolts;0,55\n"
    "B-200;Washer 8 mm;Washers;0,05\n"
)


def test_csv_delimiter_is_sniffed_and_quotes_are_honoured() -> None:
    tables = parse_delimited('a,b,c\n"x, y",2,3\n', ".csv")
    assert tables[0].rows == [["a", "b", "c"], ["x, y", "2", "3"]]
    semicolon = parse_delimited(PRICE_LIST, ".csv")
    assert semicolon[0].rows[2] == ["Article", "Name", "Group", "Price"]


def test_tsv_always_splits_on_tabs() -> None:
    tables = parse_delimited("a,b\tc\n1,2\t3\n", ".tsv")
    assert tables[0].rows == [["a,b", "c"], ["1,2", "3"]]


def test_auto_header_skips_title_lines() -> None:
    rows = parse_delimited(PRICE_LIST, ".csv")[0].rows
    assert find_header(rows, "auto") == 2
    assert find_header(rows, "first_row") == 0
    assert find_header(rows, "none") is None


def test_auto_header_refuses_a_numeric_first_row() -> None:
    rows = [["1", "2", "3"], ["4", "5", "6"]]
    assert find_header(rows, "auto") is None


def test_one_chunk_per_row_carries_caption_and_header() -> None:
    table = parse_delimited(PRICE_LIST, ".csv")[0]
    chunks = chunk_table(table, unit="row", header_mode="auto", group_by=None, words=400)

    assert len(chunks) == 3
    assert chunks[1].text == (
        "Price list 2026\nvalid from 1 January\n"
        "Article: A-101\nName: Hex bolt M10\nGroup: Bolts\nPrice: 0,55"
    )
    assert chunks[1].payload == {"table_row": 2}


def test_rows_without_header_get_numbered_columns() -> None:
    table = Table(name=None, rows=[["x", "1"], ["y", "2"]])
    chunks = chunk_table(table, unit="row", header_mode="none", group_by=None, words=400)
    assert chunks[0].text == "column 1: x\ncolumn 2: 1"


def test_group_unit_collects_rows_by_key() -> None:
    table = parse_delimited(PRICE_LIST, ".csv")[0]
    chunks = chunk_table(table, unit="group", header_mode="auto", group_by="group", words=400)

    assert [chunk.payload["table_group"] for chunk in chunks] == ["Bolts", "Washers"]
    assert "Article | Name | Group | Price" in chunks[0].text
    assert "Group: Bolts" in chunks[0].text
    assert "A-100" in chunks[0].text and "A-101" in chunks[0].text
    assert "B-200" not in chunks[0].text


def test_group_unit_without_the_key_column_falls_back_to_the_sheet() -> None:
    table = parse_delimited(PRICE_LIST, ".csv")[0]
    chunks = chunk_table(table, unit="group", header_mode="auto", group_by="Colour", words=400)
    assert len(chunks) == 1
    assert "table_group" not in chunks[0].payload


def test_sheet_unit_splits_at_the_word_budget_and_repeats_the_header() -> None:
    rows = [["name", "value"]] + [[f"item{i}", str(i)] for i in range(30)]
    chunks = chunk_table(
        Table(name="Data", rows=rows), unit="sheet", header_mode="auto", group_by=None, words=20
    )
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.text.startswith("sheet: Data\nname | value\n")
        assert chunk.payload == {"table_sheet": "Data"}
    assert sum(chunk.text.count("item") for chunk in chunks) == 30


def test_tika_sheets_are_split_and_the_leading_tab_dropped() -> None:
    text = (
        "Prices\n\tArticle\tPrice\n\tA-100\t0.40\n\n\tA-101\t0.55\n\n"
        "Stock\n\tArticle\tCount\n\tA-100\t12\n"
    )
    tables = parse_tika_sheets(text)

    assert [table.name for table in tables] == ["Prices", "Stock"]
    assert tables[0].rows == [["Article", "Price"], ["A-100", "0.40"], ["A-101", "0.55"]]
    chunks = chunk_tables(tables, unit="row", header_mode="auto", group_by=None, words=400)
    assert chunks[0].text == "sheet: Prices\nArticle: A-100\nPrice: 0.40"
    assert chunks[0].payload == {"table_sheet": "Prices", "table_row": 1}
    assert chunks[2].payload == {"table_sheet": "Stock", "table_row": 1}


def test_a_lone_header_still_yields_one_chunk() -> None:
    table = Table(name=None, rows=[["a", "b"]])
    chunks = chunk_table(table, unit="row", header_mode="first_row", group_by=None, words=400)
    assert [chunk.text for chunk in chunks] == ["a | b"]
