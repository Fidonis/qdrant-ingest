"""Config endpoints: transactional reload semantics."""

from pathlib import Path

from conftest import AUTH, ApiHarness
from support import write_connections


def test_valid_config_reports_checksum(api: ApiHarness) -> None:
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)

    config = api.client.get("/v1/config", headers=AUTH).json()
    assert config["valid"] is True
    assert config["errors"] == []
    assert config["checksum"] is not None
    assert config["applied"] is True


def test_broken_edit_keeps_the_previous_registry(api: ApiHarness) -> None:
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)
    assert len(api.client.get("/v1/jobs", headers=AUTH).json()) == 1

    # A typo lands in jobs.yaml: cron is invalid.
    api.write_jobs_yaml(api.default_job(schedule={"cron": "not a cron"}))
    reloaded = api.client.post("/v1/config/reload", headers=AUTH).json()
    assert reloaded["valid"] is False
    assert reloaded["applied"] is False
    assert any(err["field"] == "schedule.cron" for err in reloaded["errors"])

    # The previous registry keeps serving.
    jobs = api.client.get("/v1/jobs", headers=AUTH).json()
    assert len(jobs) == 1
    health = api.client.get("/health").json()
    assert health["status"] == "degraded"
    assert "cron" in health["config_error"]


def test_fixed_edit_applies_again(api: ApiHarness) -> None:
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)
    api.write_jobs_yaml(api.default_job(schedule={"cron": "not a cron"}))
    api.client.post("/v1/config/reload", headers=AUTH)

    second_job = api.default_job(
        id="job-b",
        source={"type": "local", "label": "other", "path": str(api.env.docs_dir)},
        target={"collection": "col-b"},
    )
    api.write_jobs_yaml(api.default_job(), second_job)
    reloaded = api.client.post("/v1/config/reload", headers=AUTH).json()
    assert reloaded["valid"] is True
    assert reloaded["applied"] is True
    assert len(api.client.get("/v1/jobs", headers=AUTH).json()) == 2


NEW = {"name": "db-b", "url": "http://other.test:6333"}


def test_a_reload_reads_the_connections_again(api: ApiHarness, tmp_path: Path) -> None:
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)
    write_connections(tmp_path, {"name": "db-a", "url": "http://qdrant.test:6333"}, NEW)
    api.write_jobs_yaml(api.default_job(target={"collection": "col-b", "connection": "db-b"}))

    reloaded = api.client.post("/v1/config/reload", headers=AUTH).json()

    assert reloaded["valid"] is True
    assert reloaded["connections"]["count"] == 2


def test_broken_connections_keep_the_previous_ones(api: ApiHarness, tmp_path: Path) -> None:
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)
    write_connections(tmp_path, {**NEW, "url": "other.test"})

    reloaded = api.client.post("/v1/config/reload", headers=AUTH).json()

    assert reloaded["valid"] is True
    assert reloaded["connections"]["valid"] is False
    assert reloaded["connections"]["count"] == 1
    assert "connections.yaml" in api.client.get("/health").json()["config_error"]
