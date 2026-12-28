"""section: the heading path a chunk stands under."""

import time

import pytest

from chunk import chunk_markdown
from chunk.sections import heading_paths, section_paths
from chunk.structured import chunk_structured_markdown

from conftest import EngineHarness

DOC = """intro words

# Manual

first

## Safety **rules**

wear gloves

### [Gloves](https://example.org)

size nine

## Service

call us
"""


def test_a_path_names_the_headings_above() -> None:
    assert [path for _, path in heading_paths(DOC)] == [
        "Manual",
        "Manual > Safety rules",
        "Manual > Safety rules > Gloves",
        "Manual > Service",
    ]


def test_a_comment_in_a_code_block_is_no_heading() -> None:
    text = "# Real\n\n```sh\n# comment\n~~~\n# still\n```\n\n# Next\n"
    assert [path for _, path in heading_paths(text)] == ["Real", "Next"]


def test_every_chunk_gets_its_section() -> None:
    chunks = chunk_markdown(DOC, 100, 10)
    assert section_paths(DOC, chunks) == [
        None,
        "Manual",
        "Manual > Safety rules",
        "Manual > Safety rules > Gloves",
        "Manual > Service",
    ]


def test_the_pieces_of_a_long_section_keep_it() -> None:
    body = " ".join(f"w{i}" for i in range(200))
    text = f"# One\n\n{body}\n\n# Two\n\nend"
    for chunker in (chunk_markdown, chunk_structured_markdown):
        chunks = chunker(text, 50, 5)
        sections = section_paths(text, chunks)
        assert sections == ["One"] * (len(chunks) - 1) + ["Two"]


def test_text_without_headings_has_no_section() -> None:
    assert section_paths("plain words", ["plain words"]) == [None]


def test_points_carry_the_section_and_plain_text_does_not(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# Title\n\n## Part\n\ntext")
    engine.write_doc("b.txt", "# not a heading in a text file")
    engine.runner.run_job(engine.local_job(), "manual_rest")
    by_file = {p["file_name"]: p.get("section") for p in engine.payloads()}
    assert by_file == {"a.md": "Title > Part", "b.txt": None}


@pytest.mark.parametrize(
    "line",
    ["# a" + " " * 100_000 + "x", "# " + "[" * 1_000_000, "# " + "#" * 100_000 + "x"],
    ids=["spaces", "brackets", "hashes"],
)
def test_a_very_long_heading_line_is_read_at_once(line: str) -> None:
    started = time.perf_counter()
    heading_paths(line + "\n")
    assert time.perf_counter() - started < 2


def test_a_hash_that_belongs_to_the_title_stays() -> None:
    assert [path for _, path in heading_paths("# Learning C#\n## Closed ##\n")] == [
        "Learning C#", "Learning C# > Closed"
    ]  # fmt: skip
