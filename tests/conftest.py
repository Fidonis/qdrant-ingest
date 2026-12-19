"""Shared fixtures for the test suite."""

import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from fastmcp import FastMCP

from api.metrics import Metrics
from api.rest import create_app as create_rest_app
from catalog.schema import JobConfig
from config import Settings
from engine import JobRunner, LockingRunner
from engine.service import JobEngine
from engine.tuning import TuningService
from extract import TikaClient
from mcp_app import build_mcp_server
from sources.rclone import SyncResult
from state import RunRow, StateStore
from store import QdrantWriter

from fakes.connections import FakeConnectionRegistry
from fakes.embeddings import FakeEmbeddings
from fakes.qdrant import FakeQdrant
from fakes.tika import FakeTika
from support import make_job, write_connections

API_TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {API_TOKEN}"}


@pytest.fixture
def state_store(tmp_path: Path) -> Iterator[StateStore]:
    store = StateStore(tmp_path / "state" / "ingest.db")
    yield store
    store.close()


@pytest.fixture
def fake_tika() -> FakeTika:
    return FakeTika()


@pytest.fixture
def tika_client(fake_tika: FakeTika) -> Iterator[TikaClient]:
    client = TikaClient(
        "http://tika.test", transport=fake_tika.transport(), sleep=lambda _delay: None
    )
    yield client
    client.close()


@dataclass
class EngineHarness:
    """Everything one engine test needs, wired against the fakes."""

    settings: Settings
    state: StateStore
    qdrant: FakeQdrant
    writer: QdrantWriter
    embeddings: FakeEmbeddings
    tika: FakeTika
    runner: JobRunner
    docs_dir: Path
    tika_client: TikaClient

    def write_doc(self, rel: str, content: str) -> Path:
        path = self.docs_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def local_job(self, **overrides: Any) -> JobConfig:
        kwargs: dict[str, Any] = {
            "source": {"type": "local", "label": "docs", "path": str(self.docs_dir)},
            "target": {
                "collection": "col-a",
                "acl_tags": ["team:qa"],
                "extra_payload": {"origin": "test"},
            },
            "embedding": {"model": "test-model"},
        }
        kwargs.update(overrides)
        return JobConfig.model_validate(make_job(**kwargs))

    def payloads(self, collection: str = "col-a") -> list[dict[str, Any]]:
        return self.qdrant.payloads(collection)

    def sources_in_qdrant(self, collection: str = "col-a") -> set[str]:
        return {payload["source"] for payload in self.payloads(collection)}


@pytest.fixture
def engine(tmp_path: Path, fake_tika: FakeTika) -> Iterator[EngineHarness]:
    write_connections(tmp_path)  # tmp_path/connections.yaml with connection "db-a"
    settings = Settings(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        local_dir=str(tmp_path / "local"),
        connections_file=str(tmp_path / "connections.yaml"),
    )
    state = StateStore(Path(settings.state_dir) / "ingest.db")
    fake_qdrant = FakeQdrant()
    writer = QdrantWriter(
        client=fake_qdrant,  # type: ignore[arg-type]
        meta_collection=settings.embed_meta_collection,
    )
    embeddings = FakeEmbeddings()
    tika_client = TikaClient(
        "http://tika.test", transport=fake_tika.transport(), sleep=lambda _delay: None
    )
    runner = JobRunner(
        settings,
        state,
        lambda _connection: writer,
        tika_client,
        embedder_factory=lambda _model, _data_class: embeddings,
        sync_fn=lambda _job, _settings: SyncResult(
            ok=True, returncode=0, stderr_tail="", duration_seconds=0.0
        ),
    )
    docs_dir = tmp_path / "local" / "docs"
    docs_dir.mkdir(parents=True)
    harness = EngineHarness(
        settings=settings,
        state=state,
        qdrant=fake_qdrant,
        writer=writer,
        embeddings=embeddings,
        tika=fake_tika,
        runner=runner,
        docs_dir=docs_dir,
        tika_client=tika_client,
    )
    yield harness
    state.close()
    tika_client.close()


@dataclass
class ApiHarness:
    """A TestClient over a fully wired JobEngine backed by the fakes."""

    client: TestClient
    engine: JobEngine
    env: EngineHarness
    settings: Settings
    jobs_path: Path
    metrics: Metrics

    def write_jobs_yaml(self, *jobs: dict[str, Any]) -> None:
        self.jobs_path.parent.mkdir(parents=True, exist_ok=True)
        self.jobs_path.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "defaults": {"embedding": {"model": "test-model"}},
                    "jobs": list(jobs),
                }
            ),
            encoding="utf-8",
        )

    def default_job(self, **overrides: Any) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "source": {"type": "local", "label": "docs", "path": str(self.env.docs_dir)},
            "target": {"collection": "col-a", "acl_tags": ["team:qa"]},
        }
        kwargs.update(overrides)
        return make_job(**kwargs)

    def wait_run(self, run_id: str, timeout: float = 15.0) -> RunRow:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            run = self.env.state.get_run(run_id)
            if run is not None and run.status != "running":
                return run
            time.sleep(0.02)
        raise AssertionError(f"run {run_id} did not finish within {timeout}s")


@pytest.fixture
def api(engine: EngineHarness, tmp_path: Path) -> Iterator[ApiHarness]:
    jobs_path = tmp_path / "config" / "jobs.yaml"
    settings = engine.settings.model_copy(
        update={"jobs_file": str(jobs_path), "api_token": API_TOKEN}
    )
    locking = LockingRunner(engine.runner, engine.state, lock_timeout=5.0)
    metrics = Metrics()
    registry = FakeConnectionRegistry(settings, engine.writer)
    registry.reload(initial=True)
    job_engine = JobEngine(
        settings,
        engine.state,
        registry,
        locking,
        dep_probes={
            "qdrant": engine.writer.ping,
            "embeddings": lambda: True,
            "tika": lambda: True,
        },
        environ={"QI_SECRET_WEBDAV": "davpass"},
        metrics_hook=metrics.record_run,
        tuning=TuningService(
            settings,
            engine.tika_client,
            lambda _model, _data_class: engine.embeddings,
            registry.writer,
            registry.names,
        ),
    )
    app = create_rest_app(settings, job_engine, metrics)
    harness = ApiHarness(
        client=TestClient(app),
        engine=job_engine,
        env=engine,
        settings=settings,
        jobs_path=jobs_path,
        metrics=metrics,
    )
    yield harness
    job_engine.shutdown()


@pytest.fixture
def mcp_server(api: ApiHarness) -> FastMCP:
    """A FastMCP server bound to the same engine the API harness uses."""
    return build_mcp_server(api.engine)
