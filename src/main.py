"""Service entry point: wire the settings into the engine and serve the app."""

import functools
import logging
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from api.metrics import Metrics
from api.rest import create_app as create_rest_app
from catalog.connect import CredentialRegistry
from catalog.connect_http import ClientCredentialsToken, ConnectHttpRegistry
from catalog.location import resolve_location
from catalog.secret_store import SecretStore, default_environ
from config import Settings
from connections.registry import ConnectionRegistry
from embed import DEFAULT_DATA_CLASS, EmbeddingClient, EmbeddingLimiter, LimitedEmbedder
from engine import JobRunner, LockingRunner
from engine.service import JobEngine
from engine.tuning import TuningService
from extract import DoclingClient, TikaClient
from mcp_app import OIDCValidator, build_mcp_app
from rights import derive_job_rights
from sources import sync_job
from state import StateStore

log = logging.getLogger("main")


def resolve_catalog_setting(settings: Settings) -> Settings:
    """Point `jobs_file` at whichever catalog this deployment actually has.

    The configured path wins. Only when it is absent and the legacy one is
    present does the old location take over, so an installation predating the
    catalog directory keeps running.
    """
    location = resolve_location(settings)
    if str(location.path) != settings.jobs_file:
        log.warning(
            "serving the job catalog from its legacy path %s; move it to %s",
            location.path,
            settings.jobs_file,
        )
        return settings.model_copy(update={"jobs_file": str(location.path)})
    return settings


def build_credential_registry(settings: Settings) -> CredentialRegistry | None:
    """The registry client the settings describe, or None without one."""
    if not settings.connect_url:
        return None
    if not settings.connect_token_url or not settings.connect_client_secret:
        log.error(
            "QI_CONNECT_URL is set, but QI_CONNECT_TOKEN_URL or QI_CONNECT_CLIENT_SECRET "
            "is not; jobs that reference the connection registry stay invalid"
        )
        return None
    verify: bool | str = settings.connect_ca_file or True
    cert = (
        (settings.connect_client_cert, settings.connect_client_key)
        if settings.connect_client_cert and settings.connect_client_key
        else None
    )
    token = ClientCredentialsToken(
        settings.connect_token_url,
        settings.connect_client_id,
        settings.connect_client_secret,
        timeout=settings.connect_timeout,
        verify=verify,
    )
    return ConnectHttpRegistry(
        settings.connect_url,
        token,
        service=settings.connect_service,
        service_account=settings.connect_client_id,
        timeout=settings.connect_timeout,
        verify=verify,
        cert=cert,
    )


def build_engine(
    settings: Settings,
    metrics: Metrics,
    credential_registry: CredentialRegistry | None = None,
) -> JobEngine:
    """Wire the engine.

    ``credential_registry`` answers ``${connect:<account>}`` references (see
    :func:`build_credential_registry`); without one such references are load
    errors and the local store serves every credential.
    """
    state = StateStore(Path(settings.state_dir) / "ingest.db")
    # The Qdrant instances jobs write to are declared in connections.yaml; the
    # registry resolves them and hands out one writer per connection.
    registry = ConnectionRegistry(settings)
    # Credentials resolve against the process environment and, behind it, the encrypted
    # store. The same mapping goes to the catalog loader (does the secret exist?) and to the
    # sync (what is it?): a stored value that only the loader could see would validate and
    # then fail at the first run.
    secret_store = SecretStore(settings.secrets_file, settings.connections_secret)
    environ = default_environ(secret_store)
    tika = TikaClient(
        settings.tika_url,
        timeout=settings.tika_timeout,
        ocr_language=settings.tika_ocr_language,
        pdf_ocr_strategy=settings.tika_pdf_ocr_strategy,
    )
    docling = (
        DoclingClient(
            settings.docling_url,
            api_key=settings.docling_api_key,
            timeout=settings.docling_timeout,
            poll_wait=settings.docling_poll_wait,
            ocr_languages=settings.docling_ocr_languages,
        )
        if settings.docling_url.strip()
        else None
    )

    # One shared limiter: the embeddings endpoint is a global bottleneck no
    # matter how many jobs run concurrently.
    limiter = EmbeddingLimiter(settings.embed_concurrency, settings.embed_rps)
    # One client per model and data class: the class is a header of the client,
    # and jobs of different classes run concurrently.
    clients: dict[tuple[str, str], EmbeddingClient] = {}

    def raw_client(model: str, data_class: str) -> EmbeddingClient:
        key = (model, data_class)
        if key not in clients:
            clients[key] = EmbeddingClient(
                settings.embedding_api_url,
                settings.embedding_api_key,
                model,
                data_class=data_class,
                retries=settings.embed_retries,
            )
        return clients[key]

    def embedder_for(model: str, data_class: str) -> LimitedEmbedder:
        return LimitedEmbedder(raw_client(model, data_class), limiter)

    runner = JobRunner(
        settings,
        state,
        registry.writer,
        tika,
        embedder_factory=embedder_for,
        sync_fn=functools.partial(sync_job, environ=environ, registry=credential_registry),
        rights_fn=functools.partial(
            derive_job_rights, environ=environ, registry=credential_registry
        ),
        docling=docling,
    )
    locking = LockingRunner(runner, state, settings.lock_timeout)
    return JobEngine(
        settings,
        state,
        registry,
        locking,
        environ=environ,
        secret_store=secret_store,
        credential_registry=credential_registry,
        dep_probes={
            # ping() only hits GET /models, so any model string works here; the
            # per-job models are what the runs use.
            "embeddings": lambda: raw_client("_probe", DEFAULT_DATA_CLASS).ping(),
            "tika": tika.ping,
            # Reported only where docling is configured; without it no job may
            # select it, so its absence is not a degradation.
            **({"docling": docling.ping} if docling is not None else {}),
        },
        metrics_hook=metrics.record_run,
        tuning=TuningService(
            settings,
            tika,
            embedder_for,
            registry.writer,
            registry.names,
            docling=docling,
        ),
    )


def create_app(settings: Settings, engine: JobEngine, metrics: Metrics) -> FastAPI:
    mcp_app = None
    if settings.oidc_issuer:
        validator = OIDCValidator(
            settings.oidc_issuer,
            settings.oidc_audience,
            jwks_cache_ttl=settings.oidc_jwks_cache_ttl,
            jwks_url=settings.oidc_jwks_url,
            discovery_url=settings.oidc_discovery_url,
        )
        # The app carries its own path: create_app registers it as an exact
        # route rather than mounting it, so the scope reaches it unchanged.
        mcp_app = build_mcp_app(
            engine, validator, settings.oidc_operator_role, path=settings.mcp_path
        )
    else:
        # Without an issuer there is nothing to validate tokens against, and
        # an unauthenticated MCP endpoint on this bridge would be a hole.
        log.warning("OIDC_ISSUER is unset; the MCP endpoint stays disabled")

    return create_rest_app(settings, engine, metrics, mcp_app)


def main() -> None:
    settings = resolve_catalog_setting(Settings())
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if logging.getLogger().level > logging.DEBUG:
        # httpx logs every request URL at INFO. Those URLs carry docling task
        # ids, which are the only thing guarding a converted document on the
        # server; keep them out of the log unless DEBUG is asked for.
        logging.getLogger("httpx").setLevel(logging.WARNING)
    metrics = Metrics()
    engine = build_engine(settings, metrics, build_credential_registry(settings))
    app = create_app(settings, engine, metrics)
    engine.startup()
    engine.start_change_delivery()
    try:
        uvicorn.run(
            app,
            host=settings.http_host,
            port=settings.http_port,
            log_level=settings.log_level.lower(),
        )
    finally:
        log.info("shutting down; waiting up to %.0fs for running jobs", settings.shutdown_grace)
        engine.shutdown()
        engine.wait_for_runs(settings.shutdown_grace)


if __name__ == "__main__":
    main()
