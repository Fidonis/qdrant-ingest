"""Sparse vectors (text-sparse) for hybrid collections."""

from pathlib import Path

from qdrant_client.models import Document

from catalog import load_catalog
from config import Settings
from embed.sparse import SPARSE_VECTOR_NAME, parse_version, supports_bm25
from engine.modes import job_params_sha
from store import point_vector

from conftest import EngineHarness
from support import make_job, write_catalog

# ── the contract with the search side ───────────────────────────────────────


def test_a_hybrid_point_hands_the_chunk_text_to_the_bm25_model() -> None:
    vector = point_vector([0.1, 0.2], "Die Pumpe AB-4711", hybrid=True)
    assert isinstance(vector, dict)
    assert vector[""] == [0.1, 0.2]
    sparse = vector[SPARSE_VECTOR_NAME]
    assert isinstance(sparse, Document)
    assert (sparse.text, sparse.model, sparse.options) == ("Die Pumpe AB-4711", "qdrant/bm25", None)


def test_a_dense_only_point_is_the_plain_list() -> None:
    assert point_vector([0.1, 0.2], "text", hybrid=False) == [0.1, 0.2]


def test_versions_with_the_built_in_model() -> None:
    assert parse_version("1.20.3") == (1, 20, 3)
    assert parse_version("v1.16.0-dev") == (1, 16, 0)
    assert supports_bm25("1.15.3")
    assert supports_bm25("1.18.1")
    assert not supports_bm25("1.15.2")
    assert not supports_bm25("1.14.1")


# ── catalog and parameters ───────────────────────────────────────────────────


def test_jobs_of_one_collection_must_agree_on_hybrid(tmp_path: Path) -> None:
    job_a = make_job(target={"collection": "col-a", "hybrid": True})
    job_b = make_job(
        id="job-b",
        source={"type": "local", "label": "other", "path": "/data/local/b"},
        target={"collection": "col-a"},
    )
    result = load_catalog(write_catalog(tmp_path, job_a, job_b), Settings())
    assert any(issue.field == "target.hybrid" for issue in result.errors)


def test_hybrid_changes_the_parameter_hash_only_when_set(engine: EngineHarness) -> None:
    plain = engine.local_job()
    hybrid = engine.local_job(target={"collection": "col-a", "hybrid": True})
    assert job_params_sha(plain, engine.settings) != job_params_sha(hybrid, engine.settings)


# ── writing ──────────────────────────────────────────────────────────────────


def test_a_hybrid_job_writes_both_vectors(engine: EngineHarness) -> None:
    engine.write_doc("parts.md", "# Parts\n\nThe pump AB-4711 replaces AB-4710.")
    job = engine.local_job(target={"collection": "col-h", "hybrid": True})

    run = engine.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error

    record = engine.qdrant.collections["col-h"]
    assert SPARSE_VECTOR_NAME in record["sparse"]
    point = next(iter(record["points"].values()))
    sparse = point["sparse"][SPARSE_VECTOR_NAME]
    assert isinstance(sparse, Document) and "AB-4711" in sparse.text
    assert point["vector"]  # the dense vector is still there
    assert engine.writer.has_sparse_vector("col-h")


def test_a_dense_only_job_is_unchanged(engine: EngineHarness) -> None:
    engine.write_doc("parts.md", "# Parts\n\nThe pump AB-4711.")
    run = engine.runner.run_job(engine.local_job(), "manual_rest")
    assert run.status == "success", run.error
    record = engine.qdrant.collections["col-a"]
    assert record["sparse"] is None
    assert all(point["sparse"] == {} for point in record["points"].values())


def test_turning_hybrid_on_needs_the_collection_rebuilt(engine: EngineHarness) -> None:
    engine.write_doc("parts.md", "# Parts\n\nThe pump AB-4711.")
    engine.runner.run_job(engine.local_job(), "manual_rest")
    hybrid = engine.local_job(target={"collection": "col-a", "hybrid": True})

    refused = engine.runner.run_job(hybrid, "manual_rest")
    assert refused.status == "failed"
    assert "full_scope: collection" in (refused.error or "")
    assert not engine.writer.has_sparse_vector("col-a")

    rebuilt = engine.runner.run_job(hybrid, "manual_rest", mode="full", full_scope="collection")
    assert rebuilt.status == "success", rebuilt.error
    assert engine.writer.has_sparse_vector("col-a")
    point = next(iter(engine.qdrant.collections["col-a"]["points"].values()))
    assert SPARSE_VECTOR_NAME in point["sparse"]


def test_a_qdrant_without_the_bm25_model_refuses_hybrid(engine: EngineHarness) -> None:
    engine.qdrant.version = "1.14.1"
    engine.write_doc("parts.md", "# Parts\n\nThe pump AB-4711.")
    job = engine.local_job(target={"collection": "col-h", "hybrid": True})
    run = engine.runner.run_job(job, "manual_rest")
    assert run.status == "failed"
    assert "1.15.3" in (run.error or "")
    assert "col-h" not in engine.qdrant.collections
    # Dense-only jobs do not ask.
    assert engine.runner.run_job(engine.local_job(), "manual_rest").status == "success"
