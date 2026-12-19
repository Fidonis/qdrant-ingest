"""Runs with docling extraction and with chunks the embedding model rejects."""

from collections.abc import Iterator

import pytest

from catalog.schema import JobConfig
from config import Settings
from engine import JobRunner
from engine.modes import job_params_sha
from extract import DoclingClient
from sources.rclone import SyncResult

from conftest import EngineHarness
from fakes.docling import FakeDocling


@pytest.fixture
def docling_engine(engine: EngineHarness) -> Iterator[tuple[EngineHarness, FakeDocling]]:
    fake = FakeDocling()
    client = DoclingClient(
        "http://docling.test", transport=fake.transport(), sleep=lambda _delay: None
    )
    settings = engine.settings.model_copy(update={"docling_url": "http://docling.test"})
    engine.runner = JobRunner(
        settings,
        engine.state,
        lambda _connection: engine.writer,
        engine.runner._tika,
        embedder_factory=lambda _model, _data_class: engine.embeddings,
        sync_fn=lambda _job, _settings: SyncResult(
            ok=True, returncode=0, stderr_tail="", duration_seconds=0.0
        ),
        docling=client,
    )
    yield engine, fake
    client.close()


def test_docling_job_indexes_markdown_and_marks_the_extractor(
    docling_engine: tuple[EngineHarness, FakeDocling],
) -> None:
    engine, fake = docling_engine
    fake.markdown["offer.pdf"] = "# Offer\n\n| item | price |\n|---|---|\n| A | 10 |"
    (engine.docs_dir / "offer.pdf").write_bytes(b"%PDF-sample")
    engine.write_doc("notes.md", "# Notes\n\nPlain markdown.")
    job = engine.local_job(mode="upsert", extraction={"engine": "docling"})

    run = engine.runner.run_job(job, "manual_rest")

    assert run.status == "success"
    assert run.docs_indexed == 2
    by_file = {p["file_name"]: p for p in engine.payloads()}
    assert by_file["offer.pdf"]["extraction"] == "docling"
    assert "| A | 10 |" in by_file["offer.pdf"]["text"]
    assert by_file["notes.md"]["extraction"] == "native"
    assert engine.tika.calls == 0


def test_docling_failure_falls_back_and_logs_a_warning(
    docling_engine: tuple[EngineHarness, FakeDocling],
) -> None:
    engine, fake = docling_engine
    fake.task_failure = "damaged file"
    # Enough text per page that Tika's scanned-PDF heuristic does not apply.
    engine.tika.set_response(
        "offer.pdf",
        [{"X-TIKA:content": "Offer text. " * 20, "Content-Type": "application/pdf"}],
    )
    (engine.docs_dir / "offer.pdf").write_bytes(b"%PDF-sample")
    job = engine.local_job(mode="upsert", extraction={"engine": "docling"})

    run = engine.runner.run_job(job, "manual_rest")

    assert run.status == "success"
    assert run.docs_indexed == 1
    assert engine.payloads()[0]["extraction"] == "tika"
    events = engine.state.list_events(run.run_id)
    assert any(e.level == "warning" and "damaged file" in e.message for e in events)


def test_a_chunk_above_the_context_is_split_not_fatal(engine: EngineHarness) -> None:
    engine.embeddings.max_chars = 500
    engine.write_doc("table.md", "# Table\n\n" + "cell;" * 300)  # one 1500-char "word"
    engine.write_doc("other.md", "# Other\n\nShort text.")
    job = engine.local_job(mode="upsert", chunking={"words": 120, "overlap": 20})

    run = engine.runner.run_job(job, "manual_rest")

    assert run.status == "success"
    assert run.docs_indexed == 2
    assert run.docs_failed == 0
    table = [p for p in engine.payloads() if p["file_name"] == "table.md"]
    assert len(table) > 1
    assert all(len(p["text"]) <= 500 for p in table)
    assert [p["chunk_index"] for p in sorted(table, key=lambda p: p["chunk_index"])] == list(
        range(len(table))
    )
    assert {p["total_chunks"] for p in table} == {len(table)}


def test_a_chunk_that_never_fits_fails_only_its_document(engine: EngineHarness) -> None:
    engine.embeddings.max_chars = 0  # nothing fits
    engine.write_doc("a.md", "# A\n\nAlpha.")
    job = engine.local_job(mode="upsert")

    run = engine.runner.run_job(job, "manual_rest")

    assert run.status == "success"  # the run goes on; only the document failed
    assert run.docs_failed == 1
    row = engine.state.get_document("job-a", "local://docs/a.md")
    assert row is not None and row.status == "failed_embed"


def test_params_sha_unchanged_for_jobs_without_the_new_options(
    engine: EngineHarness,
) -> None:
    settings = Settings()
    plain = engine.local_job()
    tika_explicit = engine.local_job(extraction={"engine": "tika"})
    assert job_params_sha(plain, settings) == job_params_sha(tika_explicit, settings)
    assert job_params_sha(plain, settings) != job_params_sha(
        engine.local_job(extraction={"engine": "docling"}), settings
    )
    assert job_params_sha(plain, settings) != job_params_sha(
        engine.local_job(chunking={"max_chars": 2000}), settings
    )


def test_params_sha_of_a_plain_job_is_stable() -> None:
    # The hash of a job without the new options must equal the one older
    # releases computed, or an upgrade would re-embed every document.
    job = JobConfig.model_validate(
        {
            "id": "job-a",
            "source": {"type": "local", "label": "docs", "path": "/data/local/docs"},
            "target": {"collection": "col-a", "connection": "db-a"},
            "mode": "upsert",
            "embedding": {"model": "test-model"},
        }
    )
    assert (
        job_params_sha(job, Settings())
        == "fe1b046d96fdf2360fe88da43ad8f508464caa925924c3785b341df2d4616b7f"
    )


def test_a_docling_run_clears_stale_results(
    docling_engine: tuple[EngineHarness, FakeDocling],
) -> None:
    engine, fake = docling_engine
    (engine.docs_dir / "offer.pdf").write_bytes(b"%PDF-sample")
    job = engine.local_job(mode="upsert", extraction={"engine": "docling"})

    engine.runner.run_job(job, "manual_rest")

    assert fake.cleared == [engine.settings.docling_timeout + 60.0]


def test_a_tika_run_does_not_touch_docling(
    docling_engine: tuple[EngineHarness, FakeDocling],
) -> None:
    engine, fake = docling_engine
    engine.write_doc("notes.md", "# Notes\n\nText.")
    engine.runner.run_job(engine.local_job(mode="upsert"), "manual_rest")
    assert fake.calls == 0
