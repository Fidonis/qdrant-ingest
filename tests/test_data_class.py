"""The data class of the target collection on every embedding request."""

import json
import logging

import httpx
import pytest

from embed import (
    DATA_CLASS_HEADER,
    DATA_CLASSES,
    EmbeddingClient,
    resolve_data_class,
)
from engine import JobRunner
from sources.rclone import SyncResult
from store import meta_point_id

from conftest import EngineHarness
from fakes.embeddings import FakeEmbeddings

# ── resolution ───────────────────────────────────────────────────────────────


def test_the_scale_is_the_contract_order() -> None:
    assert DATA_CLASSES == (
        "public",
        "internal",
        "partner_contact",
        "personal",
        "employee",
        "confidential",
        "special",
        "professional_secret",
    )


@pytest.mark.parametrize("meta", [None, {}, {"data_class": None}])
def test_a_collection_without_a_class_is_internal(meta: dict[str, object] | None) -> None:
    assert resolve_data_class(meta) == "internal"


@pytest.mark.parametrize("value", DATA_CLASSES)
def test_a_known_class_is_taken_as_it_is(value: str) -> None:
    assert resolve_data_class({"data_class": value}) == value


@pytest.mark.parametrize("value", ["secret", "", "Confidential", " internal", 3, ["public"]])
def test_an_unknown_class_fails_closed(value: object) -> None:
    assert resolve_data_class({"data_class": value}) == "professional_secret"


# ── client ───────────────────────────────────────────────────────────────────


class HeaderRecorder:
    def __init__(self) -> None:
        self.classes: list[str | None] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.classes.append(request.headers.get(DATA_CLASS_HEADER))
        texts = json.loads(request.content.decode("utf-8"))["input"]
        data = [{"index": i, "embedding": [0.1, 0.2]} for i in range(len(texts))]
        return httpx.Response(200, json={"data": data})


def _client(recorder: HeaderRecorder, **kwargs: str) -> EmbeddingClient:
    return EmbeddingClient(
        "http://embed.test/v1",
        api_key="test-key",
        model="stub-model",
        transport=recorder.transport(),
        sleep=lambda _delay: None,
        **kwargs,
    )


def test_every_request_carries_the_class_header() -> None:
    recorder = HeaderRecorder()
    client = _client(recorder, data_class="confidential")

    client.probe_dimension()
    client.embed_all(["a", "b", "c"], batch_size=2)

    assert recorder.classes == ["confidential"] * 3


def test_the_client_defaults_to_internal() -> None:
    recorder = HeaderRecorder()
    _client(recorder).embed_batch(["a"])
    assert recorder.classes == ["internal"]


# ── runs ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def requested(engine: EngineHarness) -> list[tuple[str, str]]:
    """Every (model, data class) the runner asks the factory for."""
    calls: list[tuple[str, str]] = []

    def factory(model: str, data_class: str) -> FakeEmbeddings:
        calls.append((model, data_class))
        return engine.embeddings

    engine.runner = JobRunner(
        engine.settings,
        engine.state,
        lambda _connection: engine.writer,
        engine.runner._tika,
        embedder_factory=factory,
        sync_fn=lambda _job, _settings: SyncResult(
            ok=True, returncode=0, stderr_tail="", duration_seconds=0.0
        ),
    )
    return calls


def _declare(engine: EngineHarness, collection: str, data_class: object) -> None:
    """The managing side records a class for a collection that is not yet indexed."""
    engine.writer.upsert_meta(collection, "test-model", engine.embeddings.dimension)
    engine.qdrant.collections[engine.settings.embed_meta_collection]["points"][
        meta_point_id(collection)
    ]["payload"]["data_class"] = data_class


def test_a_run_without_a_class_embeds_as_internal(
    engine: EngineHarness, requested: list[tuple[str, str]], caplog: pytest.LogCaptureFixture
) -> None:
    engine.write_doc("a.md", "# A\n\nAlpha.")
    with caplog.at_level(logging.INFO, logger="engine"):
        run = engine.runner.run_job(engine.local_job(mode="upsert"), "manual_rest")

    assert run.status == "success"
    assert requested  # the probe and the document
    assert {data_class for _model, data_class in requested} == {"internal"}
    assert any("data class 'internal'" in r.getMessage() for r in caplog.records)


def test_a_run_sends_the_class_of_the_collection(
    engine: EngineHarness, requested: list[tuple[str, str]]
) -> None:
    _declare(engine, "col-a", "confidential")
    engine.write_doc("a.md", "# A\n\nAlpha.")
    engine.write_doc("b.md", "# B\n\nBravo.")

    run = engine.runner.run_job(engine.local_job(mode="upsert"), "manual_rest")

    assert run.status == "success"
    assert len(requested) == 3  # the probe and both documents
    assert {data_class for _model, data_class in requested} == {"confidential"}


def test_an_unknown_class_fails_closed_and_warns(
    engine: EngineHarness, requested: list[tuple[str, str]]
) -> None:
    _declare(engine, "col-a", "top-secret")
    engine.write_doc("a.md", "# A\n\nAlpha.")

    run = engine.runner.run_job(engine.local_job(mode="upsert"), "manual_rest")

    assert {data_class for _model, data_class in requested} == {"professional_secret"}
    events = engine.state.list_events(run.run_id)
    assert any(e.level == "warning" and "'top-secret'" in e.message for e in events)


@pytest.mark.parametrize("mode", ["upsert", "full"])
def test_a_run_keeps_the_class_in_the_meta_record_and_out_of_the_points(
    engine: EngineHarness, requested: list[tuple[str, str]], mode: str
) -> None:
    _declare(engine, "col-a", "personal")
    engine.write_doc("a.md", "# A\n\nAlpha.")

    overrides = {"mode": mode, "full_scope": "collection"} if mode == "full" else {"mode": mode}
    run = engine.runner.run_job(engine.local_job(**overrides), "manual_rest")

    assert run.status == "success"
    meta = engine.writer.read_meta("col-a")
    assert meta is not None
    assert meta["data_class"] == "personal"
    assert meta["embedding_model"] == "test-model"
    assert engine.payloads()
    assert all("data_class" not in payload for payload in engine.payloads())


def test_a_dry_run_on_a_fresh_qdrant_creates_nothing(
    engine: EngineHarness, requested: list[tuple[str, str]]
) -> None:
    engine.write_doc("a.md", "# A\n\nAlpha.")

    run = engine.runner.run_job(engine.local_job(mode="upsert"), "manual_rest", dry_run=True)

    assert run.status == "success"
    assert requested == [("test-model", "internal")]
    assert engine.qdrant.collections == {}
