"""Named sources: one definition, several jobs (sources: in jobs.yaml)."""

from pathlib import Path
from typing import Any

import yaml

from catalog import load_catalog
from catalog.loader import LoadResult
from catalog.schema import S3Source, WebdavSource
from config import Settings
from sources.rclone import build_remote_config

from conftest import AUTH, ApiHarness
from support import TEST_CONNECTION

ENV = {"QI_SECRET_DAV_A": "first", "QI_SECRET_DAV_B": "second"}

CLOUD = {
    "name": "company-cloud",
    "type": "webdav",
    "url": "https://cloud.example.com/remote.php/dav/files/svc-ingest",
    "vendor": "nextcloud",
    "user": "svc-ingest",
    "pass": "${env:QI_SECRET_DAV_A}",
}


def _job(job_id: str, source: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "id": job_id,
        "source": source,
        "target": {"collection": f"col-{job_id}", "connection": TEST_CONNECTION},
        "mode": "upsert",
        **extra,
    }


def _load(
    tmp_path: Path, sources: Any, *jobs: dict[str, Any], env: dict[str, str] | None = None
) -> LoadResult:
    doc: dict[str, Any] = {
        "version": 1,
        "defaults": {"embedding": {"model": "test-model"}},
        "sources": sources,
        "jobs": list(jobs),
    }
    path = tmp_path / "jobs.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return load_catalog(path, Settings(), environ=ENV if env is None else env)


def _errors(result: LoadResult) -> list[tuple[str | None, str]]:
    return [(issue.job_id, issue.field) for issue in result.errors]


def test_two_jobs_share_one_named_source(tmp_path: Path) -> None:
    result = _load(
        tmp_path,
        [CLOUD],
        _job("hr", {"ref": "company-cloud", "path": "HR"}),
        _job("sales", {"ref": "company-cloud", "path": "/Sales/Offers/"}),
    )
    assert result.ok, result.errors
    jobs = {job.id: job for job in result.jobs}
    for job_id, path in (("hr", "HR"), ("sales", "Sales/Offers")):
        source = jobs[job_id].source
        assert isinstance(source, WebdavSource)
        assert source.url == CLOUD["url"]
        assert source.password == "QI_SECRET_DAV_A"
        assert source.path == path
        # The label stays per job: it is the job's own cache directory.
        assert source.label == job_id
        assert jobs[job_id].source_ref is not None
        assert jobs[job_id].source_ref.ref == "company-cloud"  # type: ignore[union-attr]
    assert set(result.sources) == {"company-cloud"}


def test_changing_the_credential_of_the_source_changes_every_job(tmp_path: Path) -> None:
    jobs = (
        _job("hr", {"ref": "company-cloud", "path": "HR"}),
        _job("sales", {"ref": "company-cloud", "path": "Sales"}),
    )
    rotated = {**CLOUD, "pass": "${env:QI_SECRET_DAV_B}"}
    result = _load(tmp_path, [rotated], *jobs)
    assert result.ok, result.errors
    for job in result.jobs:
        assert isinstance(job.source, WebdavSource)
        conf, remote = build_remote_config(job.source, ENV, lambda value: f"o({value})")
        assert "pass = o(second)" in conf
        assert remote == f"{job.id}:{job.source.path}"


def test_inline_sources_keep_working_next_to_named_ones(tmp_path: Path) -> None:
    inline = {"type": "local", "label": "docs", "path": "/data/local/docs"}
    result = _load(
        tmp_path,
        [CLOUD],
        _job("local", inline),
        _job("hr", {"ref": "company-cloud", "label": "hr-files"}),
    )
    assert result.ok, result.errors
    jobs = {job.id: job for job in result.jobs}
    assert jobs["local"].source_ref is None
    assert jobs["hr"].source.label == "hr-files"
    assert isinstance(jobs["hr"].source, WebdavSource)
    assert jobs["hr"].source.path == ""


def test_the_path_lands_in_the_field_of_the_type(tmp_path: Path) -> None:
    bucket = {"name": "reports", "type": "s3", "bucket": "acme", "prefix": "published/"}
    result = _load(tmp_path, [bucket], _job("q4", {"ref": "reports", "path": "2026/q4"}))
    assert result.ok, result.errors
    source = result.jobs[0].source
    assert isinstance(source, S3Source)
    assert source.prefix == "published/2026/q4"


def test_a_job_path_on_a_type_without_one_is_an_error(tmp_path: Path) -> None:
    site = {"name": "site", "type": "http", "url": "https://example.com/files/"}
    result = _load(tmp_path, [site], _job("web", {"ref": "site", "path": "docs"}))
    assert ("web", "source.path") in _errors(result)
    assert not result.jobs


def test_unknown_and_broken_sources_fail_the_jobs_that_use_them(tmp_path: Path) -> None:
    broken = {"name": "broken", "type": "webdav"}  # no url
    result = _load(
        tmp_path,
        [broken],
        _job("a", {"ref": "broken"}),
        _job("b", {"ref": "missing"}),
        _job("c", {"type": "local", "label": "c", "path": "/data/local/c"}),
    )
    errors = _errors(result)
    assert (None, "sources.broken.url") in errors
    assert ("a", "source.ref") in errors
    assert ("b", "source.ref") in errors
    assert [job.id for job in result.jobs] == ["c"]


def test_named_source_rules(tmp_path: Path) -> None:
    result = _load(
        tmp_path,
        [CLOUD, CLOUD, {**CLOUD, "name": "labelled", "label": "x"}, {"type": "local"}],
    )
    errors = _errors(result)
    assert (None, "sources.company-cloud.name") in errors  # declared twice
    assert (None, "sources.labelled.label") in errors
    assert (None, "sources[3].name") in errors


def test_reference_rules(tmp_path: Path) -> None:
    result = _load(
        tmp_path,
        [CLOUD],
        _job("dots", {"ref": "company-cloud", "path": "HR/../Board"}),
        _job("extra", {"ref": "company-cloud", "url": "https://elsewhere"}),
        {**_job("set", {"ref": "company-cloud"}), "source_ref": {"ref": "company-cloud"}},
    )
    errors = _errors(result)
    assert ("dots", "source.path") in errors
    assert ("extra", "source.url") in errors
    assert ("set", "source_ref") in errors


def test_missing_secret_of_a_named_source_is_reported_on_the_job(tmp_path: Path) -> None:
    result = _load(tmp_path, [CLOUD], _job("hr", {"ref": "company-cloud"}), env={})
    assert ("hr", "source.password") in _errors(result)


def test_a_catalog_without_sources_is_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "jobs.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "defaults": {"embedding": {"model": "m"}},
                "jobs": [_job("a", {"type": "local", "label": "a", "path": "/data/local/a"})],
            }
        ),
        encoding="utf-8",
    )
    result = load_catalog(path, Settings(), environ={})
    assert result.ok and result.sources == {}
    assert result.jobs[0].source_ref is None


# ── REST ─────────────────────────────────────────────────────────────────────


def _write(api: ApiHarness, sources: list[dict[str, Any]], *jobs: dict[str, Any]) -> None:
    api.jobs_path.parent.mkdir(parents=True, exist_ok=True)
    api.jobs_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "defaults": {"embedding": {"model": "test-model"}},
                "sources": sources,
                "jobs": list(jobs),
            }
        ),
        encoding="utf-8",
    )
    api.engine.reload_config()


def test_rest_lists_named_sources_with_their_jobs(api: ApiHarness) -> None:
    source = {**CLOUD, "pass": "${env:QI_SECRET_WEBDAV}"}
    _write(
        api,
        [source],
        _job("hr", {"ref": "company-cloud", "path": "HR"}),
        _job("sales", {"ref": "company-cloud", "path": "Sales"}),
    )
    response = api.client.get("/v1/sources", headers=AUTH)
    assert response.status_code == 200
    [listed] = response.json()
    assert listed["name"] == "company-cloud"
    assert listed["type"] == "webdav"
    assert listed["jobs"] == ["hr", "sales"]
    assert listed["definition"]["pass"] == "${env:QI_SECRET_WEBDAV}"
    assert listed["credentials"] == {
        "password": {"origin": "local", "reference": "${env:QI_SECRET_WEBDAV}"}
    }
    assert "davpass" not in response.text
    assert api.client.get("/v1/sources").status_code == 401


def test_rest_job_detail_shows_the_reference(api: ApiHarness) -> None:
    _write(
        api,
        [{**CLOUD, "pass": "${env:QI_SECRET_WEBDAV}"}],
        _job("hr", {"ref": "company-cloud", "path": "HR"}),
        _job("local", {"type": "local", "label": "l", "path": str(api.env.docs_dir)}),
    )
    config = api.client.get("/v1/jobs/hr", headers=AUTH).json()["config"]
    assert config["source"] == {"ref": "company-cloud", "path": "HR"}
    assert config["resolved_source"]["pass"] == "***"
    assert config["resolved_source"]["label"] == "hr"
    assert "source_ref" not in config
    inline = {**CLOUD, "pass": "${env:QI_SECRET_WEBDAV}", "label": "inline"}
    inline.pop("name")
    _write(api, [], _job("dav", inline))
    dav = api.client.get("/v1/jobs/dav", headers=AUTH).json()["config"]
    # What 1.2 returned for an inline webdav source, no new keys.
    assert set(dav["source"]) == {"type", "label", "url", "vendor", "user", "pass", "rclone_flags"}
    _write(
        api,
        [],
        _job("local", {"type": "local", "label": "l", "path": str(api.env.docs_dir)}),
    )
    local = api.client.get("/v1/jobs/local", headers=AUTH).json()["config"]
    assert local["source"]["type"] == "local"
    assert "source_ref" not in local and "resolved_source" not in local
