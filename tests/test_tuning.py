"""Chunk preview and sandbox ingest for tuning the chunking of a job."""

import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from catalog.schema import JobConfig
from engine.tuning import SANDBOX_PREFIX, TuningError, TuningService
from extract import DoclingClient

from conftest import AUTH, ApiHarness
from fakes.docling import FakeDocling


def _start(api: ApiHarness, **job: Any) -> None:
    api.write_jobs_yaml(api.default_job(**job))
    api.engine.startup(fire_startup_runs=False)
    api.env.write_doc("a/guide.md", "# Guide\n\n" + "one two three four five six. " * 20)
    api.env.write_doc("b/notes.txt", "alpha beta gamma.\n\ndelta epsilon zeta.")


def _wait_sandbox(api: ApiHarness, sandbox_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        body: dict[str, Any] = api.client.get(f"/v1/sandbox/{sandbox_id}", headers=AUTH).json()
        if body["status"] != "building":
            return body
        time.sleep(0.02)
    raise AssertionError("sandbox did not finish")


# ── preview ──────────────────────────────────────────────────────────────────


def test_preview_returns_chunks_and_writes_nothing(api: ApiHarness) -> None:
    _start(api)
    response = api.client.post(
        "/v1/jobs/job-a/chunk-preview",
        headers=AUTH,
        json={"files": ["a/guide.md"], "chunking": {"words": 30, "overlap": 5}},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["chunking"]["words"] == 30
    entry = body["files"][0]
    assert entry["status"] == "ok"
    assert entry["extraction"] == "native"
    assert entry["chunk_count"] == len(entry["chunks"]) > 1
    first = entry["chunks"][0]
    assert first["chars"] == len(first["text"])
    assert first["words"] <= 30 + 2  # heading words are re-prepended
    assert body["summary"]["chunks"] == entry["chunk_count"]
    # Nothing embedded, nothing written, no state, no run.
    assert api.env.embeddings.calls == 0
    assert api.env.qdrant.collections == {}
    assert api.env.state.list_documents("job-a") == []
    assert api.env.state.list_runs(job_id="job-a") == []


def test_preview_shows_the_row_chunks_of_a_table_job(api: ApiHarness) -> None:
    _start(api, chunking={"table": {"unit": "row"}})
    api.env.write_doc("c/prices.csv", "Article;Name\nA-100;Hex bolt\nA-101;Washer\n")
    response = api.client.post(
        "/v1/jobs/job-a/chunk-preview",
        headers=AUTH,
        json={"files": ["c/prices.csv"]},
    )
    assert response.status_code == 200, response.text
    entry = response.json()["files"][0]
    assert [chunk["text"] for chunk in entry["chunks"]] == [
        "Article: A-100\nName: Hex bolt",
        "Article: A-101\nName: Washer",
    ]


def test_preview_samples_the_scan_without_a_file_list(api: ApiHarness) -> None:
    _start(api)
    body = api.client.post(
        "/v1/jobs/job-a/chunk-preview", headers=AUTH, json={"sample": 5}
    ).json()
    assert sorted(entry["rel_path"] for entry in body["files"]) == ["a/guide.md", "b/notes.txt"]


def test_preview_reads_only_files_of_the_job(api: ApiHarness) -> None:
    _start(api)
    for name in ["../../etc/passwd", "missing.md"]:
        response = api.client.post(
            "/v1/jobs/job-a/chunk-preview", headers=AUTH, json={"files": [name]}
        )
        assert response.status_code == 422, name


def test_preview_refuses_an_invalid_variant(api: ApiHarness) -> None:
    _start(api)
    response = api.client.post(
        "/v1/jobs/job-a/chunk-preview", headers=AUTH, json={"chunking": {"words": 10}}
    )
    # The job's overlap (50) is not below 10 words.
    assert response.status_code == 422
    assert "overlap" in response.json()["detail"]


def test_preview_of_a_job_without_files_is_a_conflict(api: ApiHarness) -> None:
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)
    response = api.client.post("/v1/jobs/job-a/chunk-preview", headers=AUTH, json={})
    assert response.status_code == 409


# ── sandbox ──────────────────────────────────────────────────────────────────


def test_a_sandbox_holds_the_sample_with_the_jobs_rights(api: ApiHarness) -> None:
    _start(api, target={"collection": "col-a", "acl_tags": ["team:qa"], "acl_groups": ["/team"]})
    api.env.writer.write_meta_record(
        "col-a", {"embedding_model": "test-model", "vector_dimension": 8, "data_class": "personal"}
    )
    response = api.client.post(
        "/v1/sandbox",
        headers=AUTH,
        json={"job_id": "job-a", "chunking": {"words": 30, "overlap": 0}, "ttl_seconds": 600},
    )
    assert response.status_code == 202, response.text
    created = response.json()
    assert created["status"] == "building"
    assert created["collection"] == SANDBOX_PREFIX + created["id"]
    assert created["data_class"] == "personal"

    done = _wait_sandbox(api, created["id"])
    assert done["status"] == "ready", done
    assert done["documents"] == 2
    payloads = api.env.qdrant.payloads(created["collection"])
    assert len(payloads) == done["chunks"] > 0
    assert all(p["acl_groups"] == ["/team"] and p["acl_tags"] == ["team:qa"] for p in payloads)
    assert all(p["ingest_job"] == "job-a" for p in payloads)
    # The job's own collection and state are untouched.
    assert "col-a" not in api.env.qdrant.collections
    assert api.env.state.list_documents("job-a") == []
    listed = api.client.get("/v1/sandbox", headers=AUTH).json()
    assert [entry["id"] for entry in listed] == [created["id"]]


def test_a_sandbox_of_a_hybrid_job_is_hybrid(api: ApiHarness) -> None:
    _start(api, target={"collection": "col-a", "hybrid": True})
    created = api.client.post("/v1/sandbox", headers=AUTH, json={"job_id": "job-a"}).json()
    assert _wait_sandbox(api, created["id"])["status"] == "ready"
    assert api.env.writer.has_sparse_vector(created["collection"])


def test_deleting_a_sandbox_removes_collection_and_record(api: ApiHarness) -> None:
    _start(api)
    created = api.client.post("/v1/sandbox", headers=AUTH, json={"job_id": "job-a"}).json()
    _wait_sandbox(api, created["id"])
    response = api.client.delete(f"/v1/sandbox/{created['id']}", headers=AUTH)
    assert response.status_code == 200
    assert created["collection"] not in api.env.qdrant.collections
    assert api.client.get(f"/v1/sandbox/{created['id']}", headers=AUTH).status_code == 404
    assert api.client.get("/v1/sandbox", headers=AUTH).json() == []


def test_expired_sandboxes_are_swept(api: ApiHarness) -> None:
    _start(api)
    tuning = api.engine.tuning
    assert isinstance(tuning, TuningService)
    created = api.client.post(
        "/v1/sandbox", headers=AUTH, json={"job_id": "job-a", "ttl_seconds": 60}
    ).json()
    _wait_sandbox(api, created["id"])
    assert tuning.cleanup() == 0

    later = datetime.now(tz=UTC) + timedelta(seconds=120)
    tuning._clock = lambda: later  # noqa: SLF001 - the sweep's notion of now
    assert tuning.cleanup() == 1
    assert created["collection"] not in api.env.qdrant.collections
    assert tuning.list_sandboxes() == []


def test_a_ttl_out_of_range_is_refused(api: ApiHarness) -> None:
    _start(api)
    for ttl in (10, 10 * 86_400):
        response = api.client.post(
            "/v1/sandbox", headers=AUTH, json={"job_id": "job-a", "ttl_seconds": ttl}
        )
        assert response.status_code == 422


def test_health_announces_preview_and_sandbox(api: ApiHarness) -> None:
    features = api.client.get("/health").json()["features"]
    assert {"chunk_preview", "sandbox", "sandbox_readers", "hybrid", "page_numbers"} <= set(
        features
    )


def test_a_hybrid_sandbox_needs_the_bm25_model(api: ApiHarness) -> None:
    _start(api, target={"collection": "col-a", "hybrid": True})
    api.env.qdrant.version = "1.14.1"
    response = api.client.post("/v1/sandbox", headers=AUTH, json={"job_id": "job-a"})
    assert response.status_code == 409
    assert "1.15.3" in response.json()["detail"]
    assert api.client.get("/v1/sandbox", headers=AUTH).json() == []


# ── extraction variants ──────────────────────────────────────────────────────


@pytest.fixture
def docling(api: ApiHarness) -> Iterator[FakeDocling]:
    """docling-serve configured for the tuning service."""
    fake = FakeDocling()
    client = DoclingClient(
        "http://docling.test", transport=fake.transport(), sleep=lambda _delay: None
    )
    tuning = api.engine.tuning
    assert isinstance(tuning, TuningService)
    tuning._docling = client  # noqa: SLF001 - wired by main.py in production
    yield fake
    client.close()


def test_a_docling_sandbox_needs_docling(api: ApiHarness) -> None:
    _start(api)
    response = api.client.post(
        "/v1/sandbox", headers=AUTH, json={"job_id": "job-a", "extraction": {"engine": "docling"}}
    )
    assert response.status_code == 422
    assert "QI_DOCLING_URL" in response.json()["detail"]
    assert api.client.get("/v1/sandbox", headers=AUTH).json() == []


def test_an_unknown_extraction_engine_is_refused(api: ApiHarness) -> None:
    _start(api)
    response = api.client.post(
        "/v1/sandbox", headers=AUTH, json={"job_id": "job-a", "extraction": {"engine": "ocr"}}
    )
    assert response.status_code == 422


def test_a_sandbox_extracts_with_docling_and_reports_the_extractor(
    api: ApiHarness, docling: FakeDocling
) -> None:
    _start(api)
    docling.markdown["offer.pdf"] = "# Offer\n\n| item | price |\n|---|---|\n| A | 10 |"
    (api.env.docs_dir / "offer.pdf").write_bytes(b"%PDF-sample")
    response = api.client.post(
        "/v1/sandbox",
        headers=AUTH,
        json={
            "job_id": "job-a",
            "files": ["offer.pdf", "a/guide.md"],
            "extraction": {"engine": "docling", "fallback": False},
        },
    )
    assert response.status_code == 202, response.text
    created = response.json()
    assert created["extraction"] == {"engine": "docling", "fallback": False}

    done = _wait_sandbox(api, created["id"])
    assert done["status"] == "ready", done
    by_file = {entry["rel_path"]: entry for entry in done["indexed"]}
    assert by_file["offer.pdf"]["extraction"] == "docling"
    assert by_file["a/guide.md"]["extraction"] == "native"
    assert sum(entry["chunks"] for entry in done["indexed"]) == done["chunks"]
    payloads = api.env.qdrant.payloads(created["collection"])
    assert {p["rel_path"]: p["extraction"] for p in payloads}["offer.pdf"] == "docling"
    assert api.env.tika.calls == 0
    # Results of tasks given up on are cleared, as after a run.
    assert docling.cleared


def test_a_docling_failure_without_fallback_skips_the_file(
    api: ApiHarness, docling: FakeDocling
) -> None:
    _start(api)
    docling.task_failure = "damaged file"
    (api.env.docs_dir / "offer.pdf").write_bytes(b"%PDF-sample")
    created = api.client.post(
        "/v1/sandbox",
        headers=AUTH,
        json={
            "job_id": "job-a",
            "files": ["offer.pdf"],
            "extraction": {"engine": "docling", "fallback": False},
        },
    ).json()
    done = _wait_sandbox(api, created["id"])
    assert done["status"] == "ready"
    assert done["indexed"] == []
    assert done["skipped"][0]["rel_path"] == "offer.pdf"
    assert done["skipped"][0]["reason"].startswith("failed_extract")


def test_a_variant_caps_the_chunks_at_max_chars(api: ApiHarness) -> None:
    _start(api)
    body = api.client.post(
        "/v1/jobs/job-a/chunk-preview",
        headers=AUTH,
        json={"files": ["a/guide.md"], "chunking": {"max_chars": 200}},
    ).json()
    assert body["chunking"]["max_chars"] == 200
    assert body["extraction"] == {"engine": "tika", "fallback": True}
    assert all(chunk["chars"] <= 200 for chunk in body["files"][0]["chunks"])

    created = api.client.post(
        "/v1/sandbox", headers=AUTH, json={"job_id": "job-a", "chunking": {"max_chars": 200}}
    ).json()
    assert created["chunking"]["max_chars"] == 200
    assert _wait_sandbox(api, created["id"])["status"] == "ready"
    payloads = api.env.qdrant.payloads(created["collection"])
    assert all(len(p["text"]) <= 200 for p in payloads)


def test_a_variant_can_lift_the_jobs_cap(api: ApiHarness) -> None:
    _start(api, chunking={"max_chars": 300})
    kept = api.client.post(
        "/v1/jobs/job-a/chunk-preview", headers=AUTH, json={"chunking": {"words": 100}}
    ).json()
    assert kept["chunking"]["max_chars"] == 300
    lifted = api.client.post(
        "/v1/jobs/job-a/chunk-preview", headers=AUTH, json={"chunking": {"max_chars": None}}
    ).json()
    assert lifted["chunking"]["max_chars"] is None


def test_a_cap_below_the_minimum_is_refused(api: ApiHarness) -> None:
    _start(api)
    response = api.client.post(
        "/v1/sandbox", headers=AUTH, json={"job_id": "job-a", "chunking": {"max_chars": 50}}
    )
    assert response.status_code == 422


# ── rights ───────────────────────────────────────────────────────────────────


def test_a_sandbox_of_a_job_with_a_rights_provider_is_readable_by_nobody(
    api: ApiHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _start(api, target={"collection": "col-a", "acl_tags": ["team:qa"], "acl_groups": ["/team"]})
    # A provider derives the rights per folder at run time; the catalog's
    # job-wide lists are wider than what the target collection holds.
    monkeypatch.setattr(
        JobConfig, "rights_provider", property(lambda _self: object()), raising=False
    )
    created = api.client.post("/v1/sandbox", headers=AUTH, json={"job_id": "job-a"}).json()
    assert created["rights"] == "none"
    done = _wait_sandbox(api, created["id"])
    assert done["status"] == "ready", done
    payloads = api.env.qdrant.payloads(created["collection"])
    assert payloads
    for payload in payloads:
        assert payload["acl_users"] == []
        assert payload["acl_groups"] == []
        assert payload["acl_tags"] == ["team:qa"]


def test_explicit_readers_replace_a_providers_empty_rights(
    api: ApiHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _start(api, target={"collection": "col-a", "acl_tags": ["team:qa"], "acl_groups": ["/team"]})
    monkeypatch.setattr(
        JobConfig, "rights_provider", property(lambda _self: object()), raising=False
    )
    response = api.client.post(
        "/v1/sandbox",
        headers=AUTH,
        json={
            "job_id": "job-a",
            "readers": {"users": ["admin", " admin ", "ops"], "groups": ["/tuning"]},
        },
    )
    assert response.status_code == 202, response.text
    created = response.json()
    assert created["rights"] == "readers"
    assert created["readers"] == {"users": ["admin", "ops"], "groups": ["/tuning"]}
    done = _wait_sandbox(api, created["id"])
    assert done["status"] == "ready", done
    assert done["rights"] == "readers"
    payloads = api.env.qdrant.payloads(created["collection"])
    assert payloads
    for payload in payloads:
        assert payload["acl_users"] == ["admin", "ops"]
        assert payload["acl_groups"] == ["/tuning"]
        assert payload["acl_tags"] == ["team:qa"]


def test_explicit_readers_replace_the_jobs_rights(api: ApiHarness) -> None:
    _start(api, target={"collection": "col-a", "acl_users": ["someone"], "acl_groups": ["/team"]})
    created = api.client.post(
        "/v1/sandbox", headers=AUTH, json={"job_id": "job-a", "readers": {"users": ["admin"]}}
    ).json()
    assert created["rights"] == "readers"
    done = _wait_sandbox(api, created["id"])
    assert done["status"] == "ready", done
    payloads = api.env.qdrant.payloads(created["collection"])
    assert payloads
    for payload in payloads:
        assert payload["acl_users"] == ["admin"]
        assert payload["acl_groups"] == []
        assert "acl_tags" not in payload


@pytest.mark.parametrize(
    "readers",
    [
        {},
        {"users": [], "groups": []},
        {"users": [" "]},
        {"users": ["admin"], "roles": ["x"]},
        {"users": "admin"},
    ],
)
def test_a_sandbox_refuses_readers_without_anyone(api: ApiHarness, readers: Any) -> None:
    _start(api)
    response = api.client.post(
        "/v1/sandbox", headers=AUTH, json={"job_id": "job-a", "readers": readers}
    )
    assert response.status_code == 422, response.text
    assert api.client.get("/v1/sandbox", headers=AUTH).json() == []


def test_the_service_refuses_empty_readers(api: ApiHarness) -> None:
    _start(api)
    assert api.engine.tuning is not None
    job = api.engine.get_job("job-a")
    with pytest.raises(TuningError):
        api.engine.tuning.create_sandbox(
            job, files=[], sample=1, chunking=None, ttl_seconds=600, readers={"users": []}
        )


def test_a_sandbox_of_a_job_without_a_provider_keeps_the_jobs_rights(api: ApiHarness) -> None:
    _start(api, target={"collection": "col-a", "acl_groups": ["/team"]})
    created = api.client.post("/v1/sandbox", headers=AUTH, json={"job_id": "job-a"}).json()
    assert created["rights"] == "job"
