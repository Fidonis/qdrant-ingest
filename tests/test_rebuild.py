"""A full run with ``full_scope: collection`` keeps the searched collection until
the new one is complete (engine.rebuild)."""

import threading
import zipfile
from collections.abc import Callable
from typing import Any

import pytest

from catalog.schema import JobConfig
from engine.curation import Curation
from engine.rebuild import REBUILD_FIELD, is_covered, staging_collection
from state import RunRow

from conftest import ApiHarness, EngineHarness

STAGING = staging_collection("col-a")
OLD, NEW = 8, 4


def seed(engine: EngineHarness, count: int = 3, **overrides: Any) -> RunRow:
    for number in range(count):
        engine.write_doc(f"d{number}.md", f"# D{number}\n\nText number {number}.")
    run = engine.runner.run_job(engine.local_job(mode="full", **overrides), "manual_rest")
    assert run.status == "success"
    return run


def new_model(engine: EngineHarness, **overrides: Any) -> JobConfig:
    engine.embeddings.dimension = NEW
    return engine.local_job(
        mode="full", full_scope="collection", embedding={"model": "model-b"}, **overrides
    )


def while_embedding(engine: EngineHarness, action: Callable[[], None], *, after: int = 1) -> None:
    """Call ``action`` once, as the document after the first ``after`` is embedded."""
    original = engine.embeddings.embed_all
    calls = {"n": 0}

    def embed_all(texts: list[str], batch_size: int) -> list[list[float]]:
        calls["n"] += 1
        if calls["n"] == after + 1:
            action()
        return original(texts, batch_size)

    engine.embeddings.embed_all = embed_all  # type: ignore[method-assign]


def leftovers(engine: EngineHarness) -> list[str]:
    records = [str(meta["collection"]) for meta in engine.writer.meta_records()]
    return [name for name in [*engine.qdrant.collections, *records] if name == STAGING]


def test_the_old_points_are_searched_until_the_new_ones_are_complete(
    engine: EngineHarness,
) -> None:
    old = seed(engine)
    seen: list[tuple[int, set[str], object]] = []

    def look() -> None:
        meta = engine.writer.read_meta("col-a")
        assert meta is not None
        seen.append(
            (
                engine.qdrant.collections["col-a"]["dim"],
                {p["ingest_run"] for p in engine.payloads()},
                meta["embedding_model"],
            )
        )

    while_embedding(engine, look, after=2)
    run = engine.runner.run_job(new_model(engine), "manual_rest")

    assert run.status == "success"
    assert seen == [(OLD, {old.run_id}, "test-model")]
    assert engine.qdrant.collections["col-a"]["dim"] == NEW
    assert {p["ingest_run"] for p in engine.payloads()} == {run.run_id}
    assert {p["collection"] for p in engine.payloads()} == {"col-a"}
    assert len(engine.sources_in_qdrant()) == 3
    meta = engine.writer.read_meta("col-a")
    assert meta is not None and meta["embedding_model"] == "model-b"
    assert REBUILD_FIELD not in meta
    assert leftovers(engine) == []
    # The state belongs to the collection again: the next run finds nothing to do.
    assert {d.collection for d in engine.state.list_documents("job-a")} == {"col-a"}
    assert engine.state.parked_documents("job-a") == []
    again = engine.local_job(embedding={"model": "model-b"})
    assert engine.runner.run_job(again, "cron").docs_unchanged == 3


def test_a_failed_rebuild_changes_nothing(engine: EngineHarness) -> None:
    seed(engine)
    points = engine.payloads()
    rows = engine.state.list_documents("job-a")

    job = new_model(engine)
    engine.embeddings.fail_after_texts = len(engine.embeddings.texts_embedded) + 1
    run = engine.runner.run_job(job, "manual_rest")

    assert run.status == "failed"
    assert engine.qdrant.collections["col-a"]["dim"] == OLD
    assert engine.payloads() == points
    assert engine.state.list_documents("job-a") == rows
    assert engine.state.parked_documents("job-a") == []
    assert leftovers(engine) == []

    # With the old model configured again, everything is as if nothing had happened.
    engine.embeddings.fail_after_texts = None
    engine.embeddings.dimension = OLD
    back = engine.runner.run_job(engine.local_job(), "cron")
    assert (back.status, back.docs_unchanged) == ("success", 3)


def test_a_stopped_rebuild_changes_nothing(engine: EngineHarness) -> None:
    seed(engine)
    points = engine.payloads()
    answers = iter([False, True])
    run = engine.runner.run_job(
        new_model(engine), "manual_rest", should_abort=lambda: next(answers)
    )
    assert run.status == "interrupted"
    assert engine.payloads() == points
    assert leftovers(engine) == []


def test_the_same_model_is_rebuilt_in_place(engine: EngineHarness) -> None:
    seed(engine)
    (engine.docs_dir / "d0.md").unlink()
    counts: list[int] = []
    while_embedding(engine, lambda: counts.append(len(engine.payloads())))
    run = engine.runner.run_job(
        engine.local_job(mode="full", full_scope="collection"), "manual_rest"
    )
    assert run.status == "success"
    assert counts == [3]
    assert engine.sources_in_qdrant() == {"local://docs/d1.md", "local://docs/d2.md"}
    assert {p["ingest_run"] for p in engine.payloads()} == {run.run_id}


def test_a_rebuild_without_any_point_does_not_replace_the_collection(
    engine: EngineHarness,
) -> None:
    seed(engine)
    for path in engine.docs_dir.iterdir():
        path.unlink()
    job = new_model(engine)
    run = engine.runner.run_job(job, "manual_rest")
    assert run.status == "aborted_guard"
    assert len(engine.sources_in_qdrant()) == 3
    assert leftovers(engine) == []

    forced = engine.runner.run_job(job, "manual_rest", force=True)
    assert forced.status == "success"
    assert engine.sources_in_qdrant() == set()


PDF = "local://docs/report.pdf"
ZIP = "local://docs/export.zip"


def seed_pdf(engine: EngineHarness) -> None:
    """One document that needs no extraction service and one that does."""
    text = "The quarterly report has enough words on its page to count as text. " * 8
    engine.tika.set_response(
        "report.pdf", [{"X-TIKA:content": text, "Content-Type": "application/pdf"}]
    )
    engine.write_doc("a.md", "# A\n\nPlain text.")
    engine.write_doc("report.pdf", "%PDF-1.4 report")
    run = engine.runner.run_job(engine.local_job(mode="full"), "manual_rest")
    assert run.status == "success"
    assert PDF in engine.sources_in_qdrant()


def take_tika_down(engine: EngineHarness) -> None:
    engine.tika.connect_errors = 1000


def assert_refused(engine: EngineHarness, run: RunRow, lost: str) -> None:
    assert run.status == "aborted_guard"
    assert run.error is not None and lost in run.error
    assert engine.qdrant.collections["col-a"]["dim"] == OLD
    assert engine.state.parked_documents("job-a") == []
    assert leftovers(engine) == []


def test_a_rebuild_that_loses_a_searched_document_does_not_replace_the_collection(
    engine: EngineHarness,
) -> None:
    seed_pdf(engine)
    points = engine.payloads()
    rows = engine.state.list_documents("job-a")
    job = new_model(engine)
    take_tika_down(engine)
    run = engine.runner.run_job(job, "manual_rest")

    assert_refused(engine, run, PDF)
    assert run.docs_failed == 1
    assert engine.payloads() == points
    assert engine.state.list_documents("job-a") == rows

    engine.tika.connect_errors = 0
    again = engine.runner.run_job(job, "manual_rest")
    assert again.status == "success"
    assert engine.qdrant.collections["col-a"]["dim"] == NEW
    assert PDF in engine.sources_in_qdrant()


def test_force_replaces_the_collection_without_the_failed_documents(
    engine: EngineHarness,
) -> None:
    seed_pdf(engine)
    job = new_model(engine)
    take_tika_down(engine)
    run = engine.runner.run_job(job, "manual_rest", force=True)

    assert run.status == "success"
    assert engine.qdrant.collections["col-a"]["dim"] == NEW
    assert engine.sources_in_qdrant() == {"local://docs/a.md"}


def test_a_document_that_was_never_searchable_does_not_hold_the_switch(
    engine: EngineHarness,
) -> None:
    engine.write_doc("a.md", "# A\n\nPlain text.")
    engine.write_doc("broken.pdf", "%PDF-1.4 broken")
    take_tika_down(engine)
    first = engine.runner.run_job(engine.local_job(mode="full"), "manual_rest")
    assert first.status == "success" and first.docs_failed == 1

    run = engine.runner.run_job(new_model(engine), "manual_rest")
    assert run.status == "success" and run.docs_failed == 1
    assert engine.qdrant.collections["col-a"]["dim"] == NEW


def test_the_last_good_version_of_a_failed_document_holds_the_switch(
    engine: EngineHarness,
) -> None:
    seed_pdf(engine)
    engine.write_doc("report.pdf", "%PDF-1.4 a second and longer version")
    take_tika_down(engine)
    update = engine.runner.run_job(engine.local_job(), "cron")
    assert update.docs_failed == 1 and PDF in engine.sources_in_qdrant()

    run = engine.runner.run_job(new_model(engine), "manual_rest")
    assert_refused(engine, run, PDF)


def test_an_archive_that_cannot_be_read_any_more_holds_the_switch(
    engine: EngineHarness,
) -> None:
    path = engine.docs_dir / "export.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("one.md", "# One\n\nText.")
    seeded = engine.runner.run_job(
        engine.local_job(mode="full", expand_archives=True), "manual_rest"
    )
    assert seeded.status == "success"
    assert engine.sources_in_qdrant() == {f"{ZIP}!one.md"}
    engine.write_doc("a.md", "# A\n\nSo the rebuild is not empty.")
    path.write_bytes(b"no archive any more")

    run = engine.runner.run_job(new_model(engine, expand_archives=True), "manual_rest")
    assert_refused(engine, run, f"{ZIP}!one.md")


def test_hybrid_is_switched_on_next_to_the_searched_collection(engine: EngineHarness) -> None:
    seed(engine)
    target = {"collection": "col-a", "hybrid": True}
    run = engine.runner.run_job(
        engine.local_job(mode="full", full_scope="collection", target=target), "manual_rest"
    )
    assert run.status == "success", run.error
    points = engine.qdrant.collections["col-a"]["points"].values()
    assert len(points) == 3
    assert all(point["sparse"] for point in points)


def test_indexes_and_the_data_class_come_along(engine: EngineHarness) -> None:
    seed(engine)
    meta = engine.writer.read_meta("col-a")
    assert meta is not None
    engine.writer.write_meta_record("col-a", {**meta, "data_class": "internal"})
    during: list[object] = []

    def look() -> None:
        record = engine.writer.read_meta(STAGING)
        assert record is not None
        during.append(record["data_class"])

    while_embedding(engine, look)
    run = engine.runner.run_job(
        new_model(engine, document_metadata=["date", "author"]), "manual_rest"
    )
    assert run.status == "success", run.error
    # Whoever may list every collection must not find staging without its class.
    assert during == ["internal"]
    after = engine.writer.read_meta("col-a")
    assert after is not None and after["data_class"] == "internal"
    assert {"text", "source", "acl_users", "document_date", "document_author"} <= (
        engine.writer.payload_index_fields("col-a")
    )


# ── what changes while a rebuild runs ────────────────────────────────────────


def _curation(engine: EngineHarness, job: JobConfig) -> Curation:
    return Curation(engine.state, lambda _id: job, lambda _job: engine.writer)


@pytest.mark.parametrize("blocked", ["d0.md", "d2.md"])
def test_a_document_blocked_during_the_rebuild_stays_out(
    engine: EngineHarness, blocked: str
) -> None:
    """d0 is already embedded when it is blocked, d2 is not."""
    seed(engine)
    job = new_model(engine)
    source = f"local://docs/{blocked}"
    during: list[bool] = []

    def block() -> None:
        assert _curation(engine, job).block("job-a", [source]) == {"blocked": 1, "removed": 1}
        during.append(source in engine.sources_in_qdrant())

    while_embedding(engine, block)
    run = engine.runner.run_job(job, "manual_rest")
    assert run.status == "success"
    assert during == [False]
    assert source not in engine.sources_in_qdrant()
    assert len(engine.sources_in_qdrant()) == 2


def test_a_document_blocked_during_a_rebuild_that_fails_stays_out(
    engine: EngineHarness,
) -> None:
    seed(engine)
    job = new_model(engine)
    source = "local://docs/d2.md"

    def block_and_fail() -> None:
        _curation(engine, job).block("job-a", [source])
        raise RuntimeError("boom")

    while_embedding(engine, block_and_fail)
    assert engine.runner.run_job(job, "manual_rest").status == "failed"
    assert source not in engine.sources_in_qdrant()
    assert source not in engine.state.list_sources("job-a")


def test_a_document_blocked_during_the_copy_stays_out(
    engine: EngineHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(engine)
    job = new_model(engine)
    source = "local://docs/d1.md"
    copy = engine.writer.copy_points

    def copy_then_block(*args: Any, **kwargs: Any) -> int:
        copied = copy(*args, **kwargs)
        engine.state.block_document("job-a", source, None, None)
        return copied

    monkeypatch.setattr(engine.writer, "copy_points", copy_then_block)
    assert engine.runner.run_job(job, "manual_rest").status == "success"
    assert len(engine.sources_in_qdrant()) == 2
    assert source not in engine.sources_in_qdrant()


def test_a_withdrawn_right_does_not_hold_until_the_switch(engine: EngineHarness) -> None:
    seed(engine, target={"collection": "col-a", "acl_users": ["anna", "ben"]})
    readers: list[set[str]] = []
    while_embedding(
        engine,
        lambda: readers.append({user for p in engine.payloads() for user in p["acl_users"]}),
        after=0,
    )
    job = new_model(engine, target={"collection": "col-a", "acl_users": ["anna"]})
    assert engine.runner.run_job(job, "manual_rest").status == "success"
    assert readers == [{"anna"}]


def test_embedded_documents_are_covered_by_their_container() -> None:
    assert is_covered("x!y!z", {"x!y"})
    assert is_covered("x!y", {"x"})
    assert is_covered("x", {"x"})
    assert not is_covered("xy!z", {"x"})
    assert not is_covered("x", {"x!y"})


# ── a process that ends in the middle ────────────────────────────────────────


class Killed(BaseException):
    """Not an Exception: nothing in the runner gets to clean up."""


def _kill_while_copying(engine: EngineHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    def copy_points(*_args: Any, **_kwargs: Any) -> int:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(engine.writer, "copy_points", copy_points)
        with pytest.raises(Killed):
            engine.runner.run_job(new_model(engine), "manual_rest")
    engine.state.reconcile_interrupted_runs()


def test_a_switch_that_was_cut_short_is_finished_by_the_next_run(
    engine: EngineHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(engine)
    _kill_while_copying(engine, monkeypatch)
    assert engine.payloads() == []
    embedded = len(engine.embeddings.texts_embedded)

    run = engine.runner.run_job(
        engine.local_job(embedding={"model": "model-b"}), "cron"
    )
    assert (run.status, run.docs_unchanged) == ("success", 3)
    assert len(engine.embeddings.texts_embedded) == embedded
    assert len(engine.sources_in_qdrant()) == 3
    assert leftovers(engine) == []


def test_a_switch_that_was_cut_short_is_finished_at_startup(
    engine: EngineHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(engine)
    _kill_while_copying(engine, monkeypatch)
    engine.runner.rebuilds.settle_all(engine.writer, lambda _id: None)
    assert len(engine.sources_in_qdrant()) == 3
    assert engine.qdrant.collections["col-a"]["dim"] == NEW
    assert leftovers(engine) == []


def test_a_build_that_was_cut_short_is_removed_at_startup(
    engine: EngineHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(engine)
    points, rows = engine.payloads(), engine.state.list_documents("job-a")
    monkeypatch.setattr(engine.runner.rebuilds, "abandon", lambda _run_id: None)

    def kill() -> None:
        # The run is still alive: recovery must leave its staging collection alone.
        engine.runner.rebuilds.settle_all(engine.writer, lambda _id: None)
        assert STAGING in engine.qdrant.collections
        raise Killed

    while_embedding(engine, kill)
    with pytest.raises(Killed):
        engine.runner.run_job(new_model(engine), "manual_rest")
    assert leftovers(engine) != []

    engine.state.reconcile_interrupted_runs()
    engine.runner.rebuilds.settle_all(engine.writer, lambda _id: None)
    assert engine.payloads() == points
    assert engine.state.list_documents("job-a") == rows
    assert leftovers(engine) == []


def test_the_engine_settles_rebuilds_when_it_starts(
    api: ApiHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = threading.Event()
    monkeypatch.setattr(
        api.env.runner.rebuilds, "settle_all", lambda _writer, _job_of: called.set()
    )
    api.engine._settle_rebuilds()
    assert called.is_set()


def test_recovery_leaves_a_rebuild_begun_after_it_listed_the_records(
    engine: EngineHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(engine)
    with monkeypatch.context() as patch:
        patch.setattr(engine.runner.rebuilds, "abandon", lambda _run_id: None)

        def kill() -> None:
            raise Killed

        while_embedding(engine, kill)
        with pytest.raises(Killed):
            engine.runner.run_job(new_model(engine), "manual_rest")
    engine.state.reconcile_interrupted_runs()
    listed = engine.writer.meta_records()

    def recover() -> None:
        # The listing is from before this run removed the leftover and began anew.
        with monkeypatch.context() as patch:
            patch.setattr(engine.writer, "meta_records", lambda: listed)
            engine.runner.rebuilds.settle_all(engine.writer, lambda _id: None)

    while_embedding(engine, recover, after=1)
    run = engine.runner.run_job(new_model(engine), "manual_rest")

    assert run.status == "success", run.error
    assert engine.qdrant.collections["col-a"]["dim"] == NEW
    assert len(engine.sources_in_qdrant()) == 3


def test_rights_withdrawn_before_a_rebuild_in_place_hold_at_once(
    engine: EngineHarness,
) -> None:
    """The same model: the points stay searchable while they are overwritten."""
    seed(engine, target={"collection": "col-a", "acl_groups": ["/all"]})
    narrow = engine.local_job(
        mode="full",
        full_scope="collection",
        target={"collection": "col-a", "acl_groups": ["/hr"]},
    )
    engine.embeddings.fail_after_texts = len(engine.embeddings.texts_embedded) + 1

    run = engine.runner.run_job(narrow, "manual_rest")

    assert run.status == "failed"
    assert {tuple(p["acl_groups"]) for p in engine.payloads()} == {("/hr",)}
