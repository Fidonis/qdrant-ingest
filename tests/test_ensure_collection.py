"""Collection lifecycle: creation, dimension and model checks, indexes."""

from typing import Any

import httpx
import pytest
from qdrant_client import QdrantClient
from qdrant_client.http.exceptions import UnexpectedResponse

from store import DimensionMismatchError, ModelMismatchError, QdrantWriter
from store.indexes import PAYLOAD_INDEX_FIELDS, TEXT_FIELD

from conftest import EngineHarness
from fakes.qdrant import FakeQdrant


def _writer(fake: FakeQdrant) -> QdrantWriter:
    # The fake implements the client subset the writer uses.
    return QdrantWriter(client=fake, meta_collection="_collection_meta")  # type: ignore[arg-type]


def test_creates_collection_meta_and_indexes() -> None:
    fake = FakeQdrant()
    writer = _writer(fake)
    writer.ensure_collection("col-a", 768, "model-x")
    assert "col-a" in fake.collections
    assert "_collection_meta" in fake.collections
    assert fake.collections["col-a"]["indexes"] == {*PAYLOAD_INDEX_FIELDS, TEXT_FIELD}
    assert fake.collections["col-a"]["dim"] == 768


def test_ensure_is_idempotent() -> None:
    fake = FakeQdrant()
    writer = _writer(fake)
    writer.ensure_collection("col-a", 768, "model-x")
    writer.upsert_meta("col-a", "model-x", 768)
    writer.ensure_collection("col-a", 768, "model-x")
    assert fake.collections["col-a"]["dim"] == 768


class _OtherWriterIsFaster(FakeQdrant):
    """Another writer creates every collection right before this one does."""

    status, dim = 409, 0

    def create_collection(self, collection_name: str, vectors_config: Any, **kw: Any) -> None:
        if self.status == 409:
            if self.dim and collection_name != "_collection_meta":
                vectors_config = vectors_config.model_copy(update={"size": self.dim})
            super().create_collection(collection_name, vectors_config, **kw)
        raise UnexpectedResponse(self.status, "x", b"{}", httpx.Headers())


def test_a_collection_another_writer_made_meanwhile_is_used() -> None:
    fake = _OtherWriterIsFaster()
    _writer(fake).ensure_collection("col-a", 768, "model-x")
    assert set(fake.collections) == {"col-a", "_collection_meta"}
    assert fake.collections["col-a"]["indexes"] >= set(PAYLOAD_INDEX_FIELDS)


def test_a_collection_made_meanwhile_is_checked_like_any_other() -> None:
    fake = _OtherWriterIsFaster()
    fake.dim = 384
    with pytest.raises(DimensionMismatchError):
        _writer(fake).ensure_collection("col-a", 768, "model-x")


def test_another_answer_than_exists_still_fails() -> None:
    fake = _OtherWriterIsFaster()
    fake.status = 507
    with pytest.raises(UnexpectedResponse):
        _writer(fake).ensure_collection("col-a", 768, "model-x")


def test_dimension_mismatch_names_both_and_the_escape() -> None:
    fake = FakeQdrant()
    writer = _writer(fake)
    writer.ensure_collection("col-a", 768, "model-x")
    with pytest.raises(DimensionMismatchError) as excinfo:
        writer.ensure_collection("col-a", 384, "model-y")
    message = str(excinfo.value)
    assert "768" in message
    assert "384" in message
    assert "full_scope: collection" in message


def test_model_mismatch_is_refused() -> None:
    fake = FakeQdrant()
    writer = _writer(fake)
    writer.ensure_collection("col-a", 768, "model-x")
    writer.upsert_meta("col-a", "model-x", 768)
    with pytest.raises(ModelMismatchError, match="model-x"):
        writer.ensure_collection("col-a", 768, "model-y")


def test_meta_roundtrip_single_point_per_collection() -> None:
    fake = FakeQdrant()
    writer = _writer(fake)
    writer.upsert_meta("col-a", "model-x", 768)
    writer.upsert_meta("col-a", "model-x", 768)  # idempotent overwrite
    assert fake.point_count("_collection_meta") == 1
    meta = writer.read_meta("col-a")
    assert meta == {
        "collection": "col-a",
        "embedding_model": "model-x",
        "vector_dimension": 768,
    }
    assert writer.read_meta("unknown-col") is None


def test_recreate_collection_resets_points_and_indexes() -> None:
    fake = FakeQdrant()
    writer = _writer(fake)
    writer.ensure_collection("col-a", 768, "model-x")
    fake.collections["col-a"]["points"]["p1"] = {"vector": [0.0], "payload": {}}
    writer.recreate_collection("col-a", 384)
    assert fake.point_count("col-a") == 0
    assert fake.collections["col-a"]["dim"] == 384
    assert fake.collections["col-a"]["indexes"] == {*PAYLOAD_INDEX_FIELDS, TEXT_FIELD}


def test_ping_reports_transport_failures() -> None:
    fake = FakeQdrant()
    writer = _writer(fake)
    assert writer.ping() is True
    fake.raise_on_get_collections = ConnectionError("down")
    assert writer.ping() is False


def test_writer_accepts_real_client_type() -> None:
    # Interface sanity: the writer is annotated against the real client class.
    client = QdrantClient(location=":memory:")
    writer = QdrantWriter(client=client, meta_collection="_collection_meta")
    assert writer.ping()


def test_an_existing_collection_gets_the_text_index_only_when_asked(
    engine: EngineHarness,
) -> None:
    """Building the index over a filled collection takes time, so it is a decision."""
    engine.write_doc("a.md", "# A")
    engine.runner.run_job(engine.local_job(), "manual_rest")
    indexes = engine.qdrant.collections["col-a"]["indexes"]
    indexes.discard(TEXT_FIELD)

    engine.runner.run_job(engine.local_job(), "manual_rest")
    assert TEXT_FIELD not in indexes
    engine.runner.run_job(
        engine.local_job(target={"collection": "col-a", "text_index": True}), "manual_rest"
    )
    assert TEXT_FIELD in indexes
    # A second call leaves the index as it is.
    assert engine.writer.ensure_text_index("col-a") is False
