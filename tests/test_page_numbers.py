"""page_start / page_end: the pages a chunk of a PDF comes from."""

import json
from pathlib import Path
from typing import Any

import pytest

from catalog.schema import ChunkingConfig
from chunk import chunk_paragraphs
from chunk.pages import page_at, page_ranges
from config import Settings
from extract import TikaClient, process_file
from extract.xhtml import strip_with_pages, xhtml_text

from conftest import EngineHarness
from fakes.tika import FakeTika

# What Tika 4.2 answers for one three-page PDF on /rmeta/text and /rmeta/xml.
_THREE_PAGES = json.loads(
    (Path(__file__).parent / "data" / "tika" / "three-pages.pdf.json").read_text(
        encoding="utf-8"
    )
)


def _content(endpoint: str) -> str:
    content: str = _THREE_PAGES[endpoint][0]["tk:content"]
    return content


# ── XHTML ────────────────────────────────────────────────────────────────────


def test_the_xhtml_text_is_the_plain_text_tika_returns() -> None:
    text, starts = xhtml_text(_content("xml"))
    assert text == _content("text")
    assert len(starts) == 3
    assert text[starts[1] :].lstrip().startswith("Seite zwei beginnt hier.")
    assert text[starts[2] :].lstrip().startswith("Dritte Seite")


def test_entities_and_nested_divs_are_read_like_tika_does() -> None:
    xhtml = (
        '<html><head><title>A &amp; B</title></head><body>'
        '<div class="page"><p>x &lt; y</p><div class="annotation"><p>note</p></div></div>'
        '<div class="page"><p>&#246;l</p></div></body></html>'
    )
    text, starts = xhtml_text(xhtml)
    assert text == "A & Bx < ynoteöl"
    assert starts == [5, 14]


def test_stripping_moves_the_page_offsets_along() -> None:
    text, starts = strip_with_pages("\n\n  one\n\ntwo  \n", [2, 9, 15])
    assert text == "one\n\ntwo"
    assert starts == [0, 5, 8]


def test_page_at_counts_the_title_as_page_one() -> None:
    assert page_at([10, 20], 0) == 1
    assert page_at([10, 20], 10) == 1
    assert page_at([10, 20], 19) == 1
    assert page_at([10, 20], 20) == 2
    # An empty page 2: its successor starts at the same offset.
    assert page_at([0, 5, 5], 5) == 3


# ── chunk → pages ────────────────────────────────────────────────────────────


def _paged(pages: list[str]) -> tuple[str, list[int]]:
    starts, text = [], ""
    for page in pages:
        starts.append(len(text))
        text += page + "\n\n"
    return text.strip(), starts


def test_paragraph_chunks_get_their_pages() -> None:
    text, starts = _paged(
        ["alpha beta gamma.\n\ndelta epsilon.", "zeta eta theta iota.", "kappa lambda."]
    )
    chunks = chunk_paragraphs(text, words=6, overlap=0)
    assert chunks[1].startswith("zeta") and chunks[1].endswith("lambda.")
    assert page_ranges(text, starts, chunks) == [(1, 1), (2, 3)]


def test_overlapping_windows_are_found_from_the_previous_start() -> None:
    words = [f"w{i}" for i in range(30)]
    text, starts = _paged([" ".join(words[:10]), " ".join(words[10:20]), " ".join(words[20:])])
    chunks = chunk_paragraphs(text.replace("\n\n", " "), words=8, overlap=4)
    ranges = page_ranges(text, starts, chunks)
    assert ranges[0] == (1, 1)
    assert ranges[1] == (1, 2)  # w4..w11
    assert ranges[-1] == (3, 3)
    assert all(r is not None for r in ranges)


def test_repeated_text_is_matched_in_reading_order() -> None:
    text, starts = _paged(["same words here", "same words here", "same words here"])
    chunks = ["same words here", "same words here", "same words here"]
    assert page_ranges(text, starts, chunks) == [(1, 1), (2, 2), (3, 3)]


def test_a_chunk_with_added_words_is_located_by_its_ends() -> None:
    body = " ".join(f"b{i}" for i in range(20))
    text, starts = _paged([body, "c1 c2 c3 c4 c5 c6 c7 c8 c9"])
    chunk = "## Heading\n\n" + body + " c1 c2 c3 c4 c5 c6 c7 c8 c9"
    assert page_ranges(text, starts, [chunk]) == [(1, 2)]


def test_a_chunk_that_is_not_in_the_text_gets_no_pages() -> None:
    text, starts = _paged(["one two three", "four five"])
    assert page_ranges(text, starts, ["seven eight", ""]) == [None, None]


def test_without_page_markers_no_chunk_gets_pages() -> None:
    assert page_ranges("one two", [], ["one two"]) == [None]


# ── Tika client and router ───────────────────────────────────────────────────


def test_a_pdf_is_requested_as_xhtml_and_keeps_its_text(
    tmp_path: Path, fake_tika: FakeTika, tika_client: TikaClient
) -> None:
    fake_tika.xml_responses["report.pdf"] = _THREE_PAGES["xml"]
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-1.4 stand-in")

    result = tika_client.extract(path, "report.pdf", pages=True)

    assert fake_tika.paths == ["/rmeta/xml"]
    assert result.text == _content("text").strip()
    assert result.page_starts is not None and len(result.page_starts) == 3
    assert result.text[result.page_starts[1] :].lstrip().startswith("Seite zwei")
    assert result.pages == 3


def test_other_formats_stay_on_plain_text(
    tmp_path: Path, fake_tika: FakeTika, tika_client: TikaClient
) -> None:
    path = tmp_path / "letter.docx"
    path.write_bytes(b"PK stand-in")
    fake_tika.set_response(
        "letter.docx", [{"X-TIKA:content": "word " * 50, "Content-Type": "application/msword"}]
    )
    processed = process_file(path, "letter.docx", ChunkingConfig(), Settings(), tika_client)
    assert fake_tika.paths == ["/rmeta/text"]
    assert processed.page_starts is None


def test_unreadable_xhtml_falls_back_to_plain_text(
    tmp_path: Path,
    fake_tika: FakeTika,
    tika_client: TikaClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import extract.tika as tika_module

    def broken(_content: str) -> tuple[str, list[int]]:
        raise ValueError("unreadable")

    monkeypatch.setattr(tika_module, "xhtml_text", broken)
    fake_tika.set_response("report.pdf", _THREE_PAGES["text"])
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-1.4 stand-in")

    result = tika_client.extract(path, "report.pdf", pages=True)

    assert fake_tika.paths == ["/rmeta/xml", "/rmeta/text"]
    assert result.text == _content("text").strip()
    assert result.page_starts is None


# ── runner ───────────────────────────────────────────────────────────────────


def _points_by_chunk(engine: EngineHarness, rel_path: str) -> list[dict[str, Any]]:
    return sorted(
        (p for p in engine.payloads() if p["rel_path"] == rel_path),
        key=lambda p: int(p["chunk_index"]),
    )


def test_pdf_points_carry_their_page_range(engine: EngineHarness) -> None:
    engine.write_doc("report.pdf", "%PDF-1.4 stand-in")
    engine.write_doc("notes.md", "# Notes\n\n" + "markdown has no pages " * 10)
    # Without the page count: the scanned-PDF heuristic would take three pages of
    # one line each for a scan.
    engine.tika.xml_responses["report.pdf"] = [
        {k: v for k, v in _THREE_PAGES["xml"][0].items() if k != "xmpTPg:NPages"}
    ]
    job = engine.local_job(chunking={"words": 8, "overlap": 0}, mode="upsert")

    run = engine.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error

    points = _points_by_chunk(engine, "report.pdf")
    assert [(p["page_start"], p["page_end"]) for p in points] == [
        (1, 1),
        (1, 1),
        (2, 2),
        (3, 3),
    ]
    assert all("page_start" not in p for p in engine.payloads() if p["rel_path"] == "notes.md")

