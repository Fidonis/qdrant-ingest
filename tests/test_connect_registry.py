"""Source credentials from a connection registry: ${connect:<account>}."""

import functools
import logging
import shutil
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from catalog import load_catalog
from catalog.connect import RegistryCredential, RegistryError, resolve_source_secrets
from catalog.schema import JobConfig, WebdavSource
from config import Settings
from engine import JobRunner
from extract import TikaClient
from sources.rclone import _env_option, build_remote, execute_sync, sync_job

from conftest import EngineHarness
from fakes.registry import FakeRegistry
from support import TEST_CONNECTION

SECRET = "s3cr3t-from-registry"

DAV = {
    "type": "webdav",
    "label": "dav",
    "url": "https://cloud.example.com/remote.php/dav/files/svc-ingest",
    "vendor": "nextcloud",
    "pass": "${connect:svc-rag-ingest}",
}


def _registry() -> FakeRegistry:
    return FakeRegistry(
        {"svc-rag-ingest": RegistryCredential("svc-ingest", {"password": SECRET})}
    )


def _job(**source: Any) -> JobConfig:
    return JobConfig.model_validate(
        {
            "id": "dav-job",
            "source": {**DAV, **source},
            "target": {"collection": "col-a", "connection": TEST_CONNECTION},
            "mode": "upsert",
            "embedding": {"model": "test-model"},
        }
    )


# ── references ───────────────────────────────────────────────────────────────


def test_a_registry_reference_is_kept_as_its_account() -> None:
    source = _job().source
    assert isinstance(source, WebdavSource)
    assert source.password == "connect:svc-rag-ingest"
    assert source.secret_env_names() == {"password": "connect:svc-rag-ingest"}


@pytest.mark.parametrize("value", ["${connect:}", "${connect:a b}", "${connect:-x}"])
def test_a_malformed_account_is_rejected(value: str) -> None:
    with pytest.raises(ValidationError, match="registry account"):
        _job(**{"pass": value})


def _catalog(tmp_path: Path, configured: bool | None) -> list[tuple[str | None, str]]:
    path = tmp_path / "jobs.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "defaults": {"embedding": {"model": "m"}},
                "jobs": [
                    {
                        "id": "dav-job",
                        "source": DAV,
                        "target": {"collection": "c", "connection": TEST_CONNECTION},
                        "mode": "upsert",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    result = load_catalog(path, Settings(), environ={}, registry_configured=configured)
    return [(issue.job_id, issue.field) for issue in result.errors]


def test_without_a_registry_a_reference_is_a_load_error(tmp_path: Path) -> None:
    assert _catalog(tmp_path, False) == [("dav-job", "source.password")]


def test_with_a_registry_a_reference_needs_no_environment(tmp_path: Path) -> None:
    assert _catalog(tmp_path, True) == []
    assert _catalog(tmp_path, None) == []


# ── resolution ───────────────────────────────────────────────────────────────


def test_each_account_is_fetched_once_with_the_correlation_id() -> None:
    registry = FakeRegistry(
        {
            # The registry keeps the access key id as the username.
            "s3-acct": RegistryCredential("AKIA", {"secret_access_key": "SECRET"})
        }
    )
    secrets = resolve_source_secrets(
        {"access_key_id": "connect:s3-acct", "secret_access_key": "connect:s3-acct"},
        {},
        registry,
        correlation_id="run-7",
    )
    assert secrets.values == {"access_key_id": "AKIA", "secret_access_key": "SECRET"}
    assert secrets.from_registry == {"access_key_id", "secret_access_key"}
    assert registry.reads == [("s3-acct", "run-7")]
    assert SECRET not in repr(secrets) and "AKIA" not in repr(secrets)


def test_a_missing_value_or_registry_is_a_clear_error() -> None:
    empty = FakeRegistry({"svc": RegistryCredential("u", {"token": "x"})})
    with pytest.raises(RegistryError, match="has no value 'password' for field 'password'"):
        resolve_source_secrets({"password": "connect:svc"}, {}, empty, correlation_id="r")
    with pytest.raises(RegistryError, match="no connection registry is configured"):
        resolve_source_secrets({"password": "connect:svc"}, {}, None, correlation_id="r")


def test_registry_values_stay_out_of_the_config_file() -> None:
    source = _job().source
    secrets = resolve_source_secrets(
        source.secret_env_names(), {}, _registry(), correlation_id="r"
    )
    config = build_remote(source, {}, lambda value: f"obscured({value})", secrets)
    assert SECRET not in config.conf_text
    assert "pass" not in config.conf_text and "user" not in config.conf_text
    assert config.env == {
        "RCLONE_CONFIG_DAV_PASS": f"obscured({SECRET})",
        # The source names no user, so the account's username is used.
        "RCLONE_CONFIG_DAV_USER": "svc-ingest",
    }
    assert SECRET not in repr(config)


def test_a_user_in_the_job_wins_over_the_account() -> None:
    source = _job(user="other").source
    secrets = resolve_source_secrets(
        source.secret_env_names(), {}, _registry(), correlation_id="r"
    )
    config = build_remote(source, {}, lambda value: value, secrets)
    assert "user = other" in config.conf_text
    assert "RCLONE_CONFIG_DAV_USER" not in config.env


# ── sync and run ─────────────────────────────────────────────────────────────


def _fake_rclone(tmp_path: Path) -> Path:
    """An rclone stand-in: succeeds only when the password arrives in its environment."""
    script = tmp_path / "bin" / "rclone"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "#!/bin/sh\n"
        f'[ "$RCLONE_CONFIG_DAV_PASS" = "obscured({SECRET})" ] || exit 3\n'
        f'[ "$RCLONE_CONFIG_DAV_USER" = "svc-ingest" ] || exit 4\n'
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _settings(tmp_path: Path) -> Settings:
    return Settings(state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"))


def _files_under(root: Path) -> str:
    return "".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in root.rglob("*")
        if path.is_file()
    )


def test_sync_hands_the_secret_to_rclone_and_writes_none(tmp_path: Path) -> None:
    rclone = _fake_rclone(tmp_path)
    settings = _settings(tmp_path)
    registry = _registry()
    result = sync_job(
        _job(),
        settings,
        {},
        rclone_binary=str(rclone),
        obscure=lambda value: f"obscured({value})",
        registry=registry,
    )
    assert result.ok, (result.returncode, result.stderr_tail)
    assert SECRET not in _files_under(tmp_path / "state")
    assert registry.reads == [("svc-rag-ingest", "dav-job")]


def _runner(engine: EngineHarness, tika: TikaClient, registry: FakeRegistry) -> JobRunner:
    return JobRunner(
        engine.settings,
        engine.state,
        lambda _connection: engine.writer,
        tika,
        embedder_factory=lambda _model, _data_class: engine.embeddings,
        sync_fn=functools.partial(
            sync_job,
            environ={},
            rclone_binary=str(_fake_rclone(Path(engine.settings.state_dir).parent)),
            obscure=lambda value: f"obscured({value})",
            registry=registry,
        ),
    )


def test_a_run_reads_the_registry_with_its_run_id(
    engine: EngineHarness, tika_client: TikaClient, caplog: pytest.LogCaptureFixture
) -> None:
    registry = _registry()
    caplog.set_level(logging.DEBUG)
    run = _runner(engine, tika_client, registry).run_job(_job(), "manual_rest")
    assert run.status == "success", run.error
    assert registry.reads == [("svc-rag-ingest", run.run_id)]
    events = engine.state.list_events(run.run_id)
    assert SECRET not in repr(events) + caplog.text
    assert SECRET not in _files_under(Path(engine.settings.state_dir))


def test_a_refused_account_fails_the_run_with_a_clear_message(
    engine: EngineHarness, tika_client: TikaClient
) -> None:
    run = _runner(engine, tika_client, FakeRegistry({})).run_job(_job(), "manual_rest")
    assert run.status == "failed"
    assert run.error == (
        "connection registry: registry refused account 'svc-rag-ingest': CONNECT-NOT-ALLOWED"
    )
    assert run.sync_status is None
    assert engine.qdrant.payloads("col-a") == []


def test_the_variable_names_follow_rclone_for_hyphenated_labels() -> None:
    source = _job(label="hr-policies").source
    secrets = resolve_source_secrets(
        source.secret_env_names(), {}, _registry(), correlation_id="r"
    )
    config = build_remote(source, {}, lambda value: value, secrets)
    # rclone upper-cases the remote name as it is and keeps its '-'.
    assert set(config.env) == {
        "RCLONE_CONFIG_HR-POLICIES_PASS",
        "RCLONE_CONFIG_HR-POLICIES_USER",
    }


@pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone binary not on PATH")
def test_real_rclone_reads_an_option_of_a_hyphenated_remote_from_the_environment(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.md").write_text("alpha", encoding="utf-8")
    job = JobConfig.model_validate(
        {
            "id": "hr-policies",
            "source": {"type": "local", "label": "hr-policies", "path": "/data/local/x"},
            "target": {"collection": "c", "connection": TEST_CONNECTION},
            "mode": "upsert",
        }
    )
    result = execute_sync(
        "rclone",
        "[hr-policies]\ntype = alias\n",  # the remote's target only in the environment
        tmp_path / "state" / "rclone.conf",
        "hr-policies:",
        tmp_path / "dest",
        job,
        timeout_seconds=120.0,
        extra_env={_env_option("hr-policies", "remote"): str(src)},
    )
    assert result.ok, result.stderr_tail
    assert (tmp_path / "dest" / "a.md").read_text(encoding="utf-8") == "alpha"


# ── native sources (imap, graph) ─────────────────────────────────────────────


def _imap_job(**source: Any) -> JobConfig:
    return JobConfig.model_validate(
        {
            "id": "mail-job",
            "source": {
                "type": "imap",
                "label": "mail",
                "host": "imap.example.org",
                "user": "archive@example.org",
                "pass": "${connect:svc-rag-ingest}",
                **source,
            },
            "target": {"collection": "col-a", "connection": TEST_CONNECTION},
            "mode": "upsert",
            "embedding": {"model": "test-model"},
        }
    )


def test_an_imap_password_comes_from_the_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sources.native
    from catalog.schema import ImapSource
    from sources.native import resolve_source_secret
    from sources.rclone import SyncResult

    seen: dict[str, Any] = {}

    def fake_sync_native(job: JobConfig, settings: Settings, environ: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return SyncResult(ok=True, returncode=0, stderr_tail="", duration_seconds=0.0)

    monkeypatch.setattr(sources.native, "sync_native", fake_sync_native)
    registry = FakeRegistry(
        {
            "svc-rag-ingest": RegistryCredential(
                "archive@example.org", {"password": SECRET}, host="imap.example.org"
            )
        }
    )
    job = _imap_job()

    assert sync_job(job, _settings(tmp_path), environ={}, registry=registry).ok
    assert registry.reads == [("svc-rag-ingest", "mail-job")]
    assert seen == {"registry_values": {"password": SECRET}}
    source = job.source
    assert isinstance(source, ImapSource)
    assert resolve_source_secret(source, "password", {}, seen["registry_values"]) == SECRET


def test_an_imap_registry_credential_for_another_host_is_refused(tmp_path: Path) -> None:
    registry = FakeRegistry(
        {
            "svc-rag-ingest": RegistryCredential(
                "archive@example.org", {"password": SECRET}, host="mail.other.example"
            )
        }
    )
    with pytest.raises(RegistryError, match="belongs to host"):
        sync_job(_imap_job(), _settings(tmp_path), environ={}, registry=registry)


def test_an_imap_job_without_registry_references_reads_its_own_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sources.native
    from sources.rclone import SyncResult

    seen: dict[str, Any] = {}

    def fake_sync_native(job: JobConfig, settings: Settings, environ: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return SyncResult(ok=True, returncode=0, stderr_tail="", duration_seconds=0.0)

    monkeypatch.setattr(sources.native, "sync_native", fake_sync_native)
    registry = _registry()
    job = _imap_job(**{"pass": "${env:QI_SECRET_MAIL_PASS}"})

    environ = {"QI_SECRET_MAIL_PASS": "x"}
    assert sync_job(job, _settings(tmp_path), environ=environ, registry=registry).ok
    assert registry.reads == []
    assert seen == {}
