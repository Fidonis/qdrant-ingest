"""Quality flags, review before indexing and the block list."""

from typing import Any

from extract.quality import assess
from extract.router import ProcessedFile

from conftest import AUTH, ApiHarness, EngineHarness

PROSE = "This paragraph is an ordinary sentence of readable text for the check. " * 5
SOURCE_A = "local://docs/a.md"


def _scanned_pdf(engine: EngineHarness, name: str = "scan.pdf") -> None:
    engine.tika.set_response(
        name,
        [{"X-TIKA:content": "p. 1", "Content-Type": "application/pdf", "xmpTPg:NPages": "3"}],
    )
    engine.write_doc(name, "binary")


# ── quality flags ────────────────────────────────────────────────────────────


def test_a_scanned_pdf_without_text_is_flagged(engine: EngineHarness) -> None:
    _scanned_pdf(engine)

    engine.runner.run_job(engine.local_job(), "manual_rest")

    flagged = engine.state.quality_of("job-a", ["local://docs/scan.pdf"])
    assert flagged["local://docs/scan.pdf"]["flags"] == ["scanned"]
    assert "scan" in flagged["local://docs/scan.pdf"]["detail"]


def test_an_empty_file_is_flagged_and_a_fixed_one_cleared(engine: EngineHarness) -> None:
    path = engine.write_doc("a.md", "   ")
    job = engine.local_job()
    engine.runner.run_job(job, "manual_rest")
    assert engine.state.quality_of("job-a", [SOURCE_A])[SOURCE_A]["flags"] == ["empty"]

    path.write_text("# A\n\n" + PROSE, encoding="utf-8")
    engine.runner.run_job(job, "manual_rest")

    assert engine.state.quality_of("job-a", [SOURCE_A]) == {}


def test_garbled_text_is_flagged_but_still_indexed(engine: EngineHarness) -> None:
    engine.tika.set_response(
        "garbled.pdf",
        [
            {
                "X-TIKA:content": "(cid:12)(cid:40)(cid:7) " * 40,
                "Content-Type": "application/pdf",
                "xmpTPg:NPages": "1",
            }
        ],
    )
    engine.write_doc("garbled.pdf", "binary")

    run = engine.runner.run_job(engine.local_job(), "manual_rest")

    assert run.docs_indexed == 1
    quality = engine.state.quality_of("job-a", ["local://docs/garbled.pdf"])
    assert quality["local://docs/garbled.pdf"]["flags"] == ["garbled"]


def test_the_checks_leave_good_prose_and_number_tables_alone() -> None:
    assert assess(ProcessedFile(status="ok", text=PROSE, format_class="document")).flags == []
    numbers = "1;2;3\n" * 200
    table = ProcessedFile(status="ok", text=numbers, format_class="spreadsheet_text")
    assert assess(table).flags == []
    mojibake = ProcessedFile(
        status="ok", text=PROSE.replace("ordinary", "GrÃ¶ÃŸe Ã¤rger"), format_class="web"
    )
    assert assess(mojibake).flags == ["garbled"]


def test_the_document_listing_shows_the_flags(api: ApiHarness) -> None:
    _scanned_pdf(api.env)
    api.env.write_doc("a.md", "# A\n\n" + PROSE)
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)
    api.wait_run(api.engine.trigger_run("job-a", "manual_rest")["run_id"])

    items = api.client.get("/v1/jobs/job-a/documents", headers=AUTH).json()["items"]
    by_source = {item["source"]: item for item in items}
    assert by_source[SOURCE_A]["quality"] is None
    assert by_source["local://docs/scan.pdf"]["quality"]["flags"] == ["scanned"]

    listing = api.client.get("/v1/jobs/job-a/quality", headers=AUTH).json()
    assert listing["total"] == 1
    assert listing["items"][0]["rel_path"] == "scan.pdf"
    assert listing["items"][0]["status"] == "skipped_no_text"


# ── review ───────────────────────────────────────────────────────────────────


def test_review_keeps_new_documents_pending_until_approved(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\n" + PROSE)
    job = engine.local_job(review="new")

    run = engine.runner.run_job(job, "manual_rest")
    assert run.docs_indexed == 0
    assert engine.sources_in_qdrant() == set()
    row = engine.state.get_document("job-a", SOURCE_A)
    assert row is not None and row.status == "pending_review"
    events = [event.message for event in engine.state.list_events(run.run_id)]
    assert "1 new documents wait for review" in events

    # Unchanged and not approved: stays pending.
    engine.runner.run_job(job, "manual_rest")
    assert engine.sources_in_qdrant() == set()

    engine.state.approve_documents("job-a", [SOURCE_A], "reviewer")
    run = engine.runner.run_job(job, "manual_rest")
    assert run.docs_indexed == 1
    assert engine.sources_in_qdrant() == {SOURCE_A}


def test_switching_review_on_keeps_indexed_documents_through_a_full_run(
    engine: EngineHarness,
) -> None:
    engine.write_doc("a.md", "# A\n\n" + PROSE)
    engine.runner.run_job(engine.local_job(), "manual_rest")
    engine.write_doc("b.md", "# B\n\n" + PROSE)

    engine.runner.run_job(engine.local_job(review="new", mode="full"), "manual_rest")

    assert engine.sources_in_qdrant() == {SOURCE_A}
    row = engine.state.get_document("job-a", "local://docs/b.md")
    assert row is not None and row.status == "pending_review"


def test_review_flagged_holds_back_only_flagged_documents(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\n" + PROSE)
    engine.write_doc("b.md", "# B\n\n" + "�" * 300)

    engine.runner.run_job(engine.local_job(review="flagged"), "manual_rest")

    assert engine.sources_in_qdrant() == {SOURCE_A}


def test_append_indexes_an_approved_document(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\n" + PROSE)
    job = engine.local_job(review="new", mode="append")
    engine.runner.run_job(job, "manual_rest")
    engine.state.approve_documents("job-a", [SOURCE_A], None)

    engine.runner.run_job(job, "manual_rest")

    assert engine.sources_in_qdrant() == {SOURCE_A}


def test_review_api_approves_and_rejects(api: ApiHarness) -> None:
    api.env.write_doc("a.md", "# A\n\n" + PROSE)
    api.env.write_doc("b.md", "# B\n\n" + PROSE)
    api.write_jobs_yaml(api.default_job(review="new"))
    api.engine.startup(fire_startup_runs=False)
    api.wait_run(api.engine.trigger_run("job-a", "manual_rest")["run_id"])
    pending = api.client.get(
        "/v1/jobs/job-a/documents", headers=AUTH, params={"status": "pending_review"}
    ).json()
    assert pending["total"] == 2

    approve = api.client.post(
        "/v1/jobs/job-a/review",
        headers=AUTH,
        json={"sources": [SOURCE_A], "decision": "approve", "by": "jdoe"},
    )
    reject = api.client.post(
        "/v1/jobs/job-a/review",
        headers=AUTH,
        json={"sources": ["local://docs/b.md"], "decision": "reject"},
    )
    assert approve.json() == {"approved": 1}
    assert reject.json() == {"rejected": 1, "removed": 0}

    api.wait_run(api.engine.trigger_run("job-a", "manual_rest")["run_id"])
    assert api.env.sources_in_qdrant() == {SOURCE_A}
    blocks = api.client.get("/v1/jobs/job-a/blocks", headers=AUTH).json()["items"]
    assert [(item["source"], item["reason"]) for item in blocks] == [
        ("local://docs/b.md", "rejected in review")
    ]


def test_review_refuses_a_foreign_source(api: ApiHarness) -> None:
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)
    body: dict[str, Any] = {"sources": ["s3://elsewhere/x.pdf"], "decision": "approve"}

    response = api.client.post("/v1/jobs/job-a/review", headers=AUTH, json=body)

    assert response.status_code == 422
    assert api.client.post("/v1/jobs/nope/review", headers=AUTH, json=body).status_code == 404


# ── block list ───────────────────────────────────────────────────────────────


def test_a_blocked_file_is_removed_and_not_indexed_again(api: ApiHarness) -> None:
    api.env.write_doc("a.md", "# A\n\n" + PROSE)
    api.env.write_doc("b.md", "# B\n\n" + PROSE)
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)
    api.wait_run(api.engine.trigger_run("job-a", "manual_rest")["run_id"])
    assert api.env.sources_in_qdrant() == {SOURCE_A, "local://docs/b.md"}

    response = api.client.post(
        "/v1/jobs/job-a/blocks",
        headers=AUTH,
        json={"sources": [SOURCE_A], "reason": "outdated", "by": "jdoe"},
    )
    assert response.json() == {"blocked": 1, "removed": 1}
    assert api.env.sources_in_qdrant() == {"local://docs/b.md"}

    run = api.wait_run(api.engine.trigger_run("job-a", "manual_rest")["run_id"])
    assert run.status == "success"
    assert run.docs_deleted == 0
    assert api.env.sources_in_qdrant() == {"local://docs/b.md"}
    assert api.env.state.get_document("job-a", SOURCE_A) is None

    unblock = api.client.delete(
        "/v1/jobs/job-a/blocks", headers=AUTH, params={"source": SOURCE_A}
    )
    assert unblock.status_code == 200
    api.wait_run(api.engine.trigger_run("job-a", "manual_rest")["run_id"])
    assert SOURCE_A in api.env.sources_in_qdrant()
    again = api.client.delete("/v1/jobs/job-a/blocks", headers=AUTH, params={"source": SOURCE_A})
    assert again.status_code == 404


def test_a_blocked_file_is_skipped_in_append_and_full_runs(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\n" + PROSE)
    engine.write_doc("b.md", "# B\n\n" + PROSE)
    engine.state.block_document("job-a", SOURCE_A, None, None)

    for mode in ("append", "full"):
        engine.runner.run_job(engine.local_job(mode=mode), "manual_rest")
        assert engine.sources_in_qdrant() == {"local://docs/b.md"}


def test_the_features_announce_curation(api: ApiHarness) -> None:
    features = api.client.get("/health").json()["features"]
    assert {"quality", "review", "blocks", "tables"} <= set(features)


def test_a_pdf_without_any_text_is_flagged_as_scanned(engine: EngineHarness) -> None:
    engine.tika.set_response(
        "blank.pdf", [{"X-TIKA:content": "", "Content-Type": "application/pdf"}]
    )
    engine.write_doc("blank.pdf", "binary")

    engine.runner.run_job(engine.local_job(), "manual_rest")

    quality = engine.state.quality_of("job-a", ["local://docs/blank.pdf"])
    assert quality["local://docs/blank.pdf"]["flags"] == ["scanned"]


def test_a_log_file_with_few_letters_is_not_garbled() -> None:
    log = "2026-12-18 10:00:01.123 [42] 200 0.003s /v1/x\n" * 20
    assert assess(ProcessedFile(status="ok", text=log, format_class="plaintext")).flags == []


def test_switching_review_off_indexes_the_waiting_documents(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\n" + PROSE)
    engine.runner.run_job(engine.local_job(review="new"), "manual_rest")
    assert engine.sources_in_qdrant() == set()

    engine.runner.run_job(engine.local_job(), "manual_rest")

    assert engine.sources_in_qdrant() == {SOURCE_A}


def test_review_flagged_releases_a_document_that_is_no_longer_flagged(
    engine: EngineHarness,
) -> None:
    engine.write_doc("a.md", "# A\n\n" + PROSE)
    engine.runner.run_job(engine.local_job(review="new"), "manual_rest")

    engine.runner.run_job(engine.local_job(review="flagged"), "manual_rest")

    assert engine.sources_in_qdrant() == {SOURCE_A}


def test_a_document_that_vanished_and_comes_back_is_reviewed_again(
    engine: EngineHarness,
) -> None:
    path = engine.write_doc("a.md", "# A\n\n" + PROSE)
    for index in range(4):
        engine.write_doc(f"k{index}.md", f"# K{index}\n\n" + PROSE)
    job = engine.local_job(review="new")
    engine.runner.run_job(job, "manual_rest")
    engine.state.approve_documents("job-a", [SOURCE_A], None)
    engine.runner.run_job(job, "manual_rest")
    assert SOURCE_A in engine.sources_in_qdrant()

    path.unlink()
    engine.runner.run_job(job, "manual_rest")
    path.write_text("# A\n\n" + PROSE, encoding="utf-8")
    engine.runner.run_job(job, "manual_rest")

    row = engine.state.get_document("job-a", SOURCE_A)
    assert row is not None and row.status == "pending_review"
    assert SOURCE_A not in engine.sources_in_qdrant()


def test_a_run_removes_what_it_indexed_while_the_document_was_blocked(
    engine: EngineHarness,
) -> None:
    engine.write_doc("a.md", "# A\n\n" + PROSE)
    job = engine.local_job()
    engine.runner.run_job(job, "manual_rest")
    # The block lands while a run is writing the document: the row and points stay.
    with engine.state._write() as conn:
        conn.execute(
            "INSERT INTO document_blocks (job_id, source, blocked_at) VALUES (?, ?, ?)",
            ("job-a", SOURCE_A, "2026-12-18T10:00:00+00:00"),
        )

    engine.runner.run_job(job, "manual_rest")

    assert engine.sources_in_qdrant() == set()
    assert engine.state.get_document("job-a", SOURCE_A) is None


def test_a_document_read_in_part_is_flagged_and_indexed(engine: EngineHarness) -> None:
    engine.tika.set_response(
        "report.docx",
        [
            {
                "X-TIKA:content": PROSE,
                "Content-Type": "application/msword",
                "X-TIKA:EXCEPTION:embedded_exception": (
                    "org.example.ParseException: broken table\n\tat org.example.Parser"
                ),
            }
        ],
    )
    engine.write_doc("report.docx", "binary")
    engine.runner.run_job(engine.local_job(), "manual_rest")

    source = "local://docs/report.docx"
    quality = engine.state.quality_of("job-a", [source])[source]
    assert quality["flags"] == ["partial"]
    assert "broken table" in quality["detail"]
    # The stack trace stays out of the record.
    assert "org.example.Parser" not in quality["detail"]
    assert source in engine.sources_in_qdrant()


def test_a_warning_of_the_extractor_is_no_flag() -> None:
    processed = ProcessedFile(
        status="ok",
        text=PROSE,
        format_class="document",
        problems=["X-TIKA:EXCEPTION:warn: a font was replaced"],
    )
    assert assess(processed).flags == []
