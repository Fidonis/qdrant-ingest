"""chunking.table and document_metadata end to end, and their compatibility."""

import pytest
from pydantic import ValidationError

from catalog.schema import JobConfig
from engine.modes import job_params_sha, with_option_params
from extract.metadata import document_properties, normalize_date

from conftest import EngineHarness
from support import make_job

PRICE_LIST = (
    "Price list 2026\n"
    "\n"
    "Article;Name;Price\n"
    "A-100;Hex bolt M8;0,40\n"
    "A-101;Hex bolt M10;0,55\n"
    "B-200;Washer 8 mm;0,05\n"
)


def test_a_price_list_becomes_one_point_per_article_with_the_header(
    engine: EngineHarness,
) -> None:
    engine.write_doc("prices.csv", PRICE_LIST)
    job = engine.local_job(chunking={"table": {"unit": "row"}})

    run = engine.runner.run_job(job, "manual_rest")

    assert run.status == "success"
    points = sorted(engine.payloads(), key=lambda payload: payload["chunk_index"])
    assert len(points) == 3
    hit = next(point for point in points if "A-101" in point["text"])
    assert hit["text"] == "Price list 2026\nArticle: A-101\nName: Hex bolt M10\nPrice: 0,55"
    assert hit["table_row"] == 2
    assert hit["source"] == "local://docs/prices.csv"
    indexes = engine.writer.payload_index_fields("col-a")
    assert {"table_sheet", "table_row", "table_group"} <= indexes


def test_without_the_option_tables_are_chunked_as_before(engine: EngineHarness) -> None:
    engine.write_doc("prices.csv", PRICE_LIST)
    job = engine.local_job()

    engine.runner.run_job(job, "manual_rest")

    payloads = engine.payloads()
    assert any("A-100" in payload["text"] and "A-101" in payload["text"] for payload in payloads)
    assert all("table_row" not in payload for payload in payloads)
    assert "table_row" not in engine.writer.payload_index_fields("col-a")


def test_document_date_and_author_are_written_when_asked_for(engine: EngineHarness) -> None:
    engine.tika.set_response(
        "letter.pdf",
        [
            {
                "X-TIKA:content": "A letter with enough text to pass the scanned page check. " * 4,
                "Content-Type": "application/pdf",
                "xmpTPg:NPages": "1",
                "dcterms:created": "2026-03-04T10:15:00+01:00",
                "dc:creator": "Jane  Example",
            }
        ],
    )
    engine.write_doc("letter.pdf", "binary")
    job = engine.local_job(document_metadata=["date", "author"])

    engine.runner.run_job(job, "manual_rest")

    payload = engine.payloads()[0]
    assert payload["document_date"] == "2026-03-04T09:15:00Z"
    assert payload["document_author"] == "Jane Example"
    assert {"document_date", "document_author"} <= engine.writer.payload_index_fields("col-a")


def test_document_metadata_is_not_written_by_default(engine: EngineHarness) -> None:
    engine.tika.set_response(
        "letter.pdf",
        [
            {
                "X-TIKA:content": "A letter with enough text to pass the scanned page check. " * 4,
                "Content-Type": "application/pdf",
                "xmpTPg:NPages": "1",
                "dc:creator": "Jane Example",
            }
        ],
    )
    engine.write_doc("letter.pdf", "binary")

    engine.runner.run_job(engine.local_job(), "manual_rest")

    assert "document_author" not in engine.payloads()[0]


def test_a_mail_sender_wins_over_the_creator() -> None:
    found = document_properties(
        {"Message-From": "Max <max@example.com>", "dc:creator": "other", "dcterms:created": "x"}
    )
    assert found == {"author": "Max <max@example.com>"}
    assert normalize_date("2026-01-02") == "2026-01-02T00:00:00Z"
    assert normalize_date("yesterday") is None


def test_jobs_without_the_options_keep_their_params_hash(engine: EngineHarness) -> None:
    plain = engine.local_job()
    base = job_params_sha(plain, engine.settings)
    assert with_option_params(base, plain) == base

    tables = engine.local_job(chunking={"table": {"unit": "row"}})
    metadata = engine.local_job(document_metadata=["date"])
    hashes = {
        with_option_params(job_params_sha(job, engine.settings), job) for job in (tables, metadata)
    }
    assert base not in hashes and len(hashes) == 2


def test_turning_the_option_on_reindexes_the_table(engine: EngineHarness) -> None:
    engine.write_doc("prices.csv", PRICE_LIST)
    engine.runner.run_job(engine.local_job(), "manual_rest")

    run = engine.runner.run_job(engine.local_job(chunking={"table": {}}), "manual_rest")

    assert run.docs_indexed == 1
    assert len(engine.payloads()) == 3


def test_group_unit_needs_a_key_column() -> None:
    with pytest.raises(ValidationError, match="group_by"):
        JobConfig.model_validate(make_job(chunking={"table": {"unit": "group"}}))
    with pytest.raises(ValidationError, match="group_by"):
        JobConfig.model_validate(make_job(chunking={"table": {"group_by": "x"}}))


def test_extra_payload_may_not_shadow_fields_the_options_write() -> None:
    with pytest.raises(ValidationError, match="document_date"):
        JobConfig.model_validate(
            make_job(
                document_metadata=["date"],
                target={"collection": "c", "extra_payload": {"document_date": "x"}},
            )
        )
    # Without the option the name is free, as it was before.
    JobConfig.model_validate(
        make_job(target={"collection": "c", "extra_payload": {"document_date": "x"}})
    )


def test_turning_the_table_option_on_leaves_other_files_alone(engine: EngineHarness) -> None:
    engine.write_doc("prices.csv", PRICE_LIST)
    engine.write_doc("notes.md", "# Notes\n\nNothing tabular here.")
    engine.runner.run_job(engine.local_job(), "manual_rest")

    run = engine.runner.run_job(engine.local_job(chunking={"table": {}}), "manual_rest")

    assert run.docs_indexed == 1
    assert run.docs_unchanged == 1


LONG_ROWS = "Article;Description\n" + "".join(
    f"A-{n};" + " ".join(f"word{n}-{i}" for i in range(60)) + "\n" for n in (1, 2)
)


def test_max_chars_caps_row_chunks_and_each_piece_keeps_its_row(
    engine: EngineHarness,
) -> None:
    engine.write_doc("long.csv", LONG_ROWS)
    job = engine.local_job(chunking={"table": {"unit": "row"}, "max_chars": 200})

    run = engine.runner.run_job(job, "manual_rest")

    assert run.status == "success"
    points = engine.payloads()
    assert all(len(point["text"]) <= 200 for point in points)
    rows = {point["table_row"] for point in points}
    assert rows == {1, 2}
    assert len(points) > 2


def test_a_row_chunk_split_by_the_endpoint_keeps_its_row(engine: EngineHarness) -> None:
    engine.write_doc("long.csv", LONG_ROWS)
    engine.embeddings.max_chars = 300
    job = engine.local_job(chunking={"table": {"unit": "row"}})

    run = engine.runner.run_job(job, "manual_rest")

    assert run.status == "success"
    points = engine.payloads()
    assert len(points) > 2
    assert {point["table_row"] for point in points} == {1, 2}
    assert all(len(point["text"]) <= 300 for point in points)


def test_a_sheet_converted_by_docling_keeps_its_own_chunks() -> None:
    from catalog.schema import ChunkingConfig
    from extract.router import ProcessedFile
    from extract.tables import apply_table_options

    processed = ProcessedFile(
        status="ok",
        chunks=["| Article | Name |\n|-|-|\n| A-100 | Hex bolt |"],
        text="| Article | Name |\n|-|-|\n| A-100 | Hex bolt |",
        format_class="spreadsheet_tika",
        extraction="docling",
    )
    chunking = ChunkingConfig.model_validate({"table": {"unit": "row"}})

    assert apply_table_options(processed, "prices.xlsx", chunking) is processed
