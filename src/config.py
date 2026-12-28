"""Runtime configuration.

Every tunable is an environment variable with the ``QI_`` prefix so the
container contract stays greppable in one place. ``OIDC_ISSUER`` is the one
exception: it is shared verbatim with the surrounding stack and keeps its
unprefixed name.
"""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_NAME = "qdrant-ingest"
APP_VERSION = "1.4.0"


class Settings(BaseSettings):
    """Environment-backed service configuration."""

    model_config = SettingsConfigDict(env_prefix="QI_", case_sensitive=False, extra="ignore")

    # Embeddings
    #
    # The model is not configured here any more: it lives in jobs.yaml
    # (defaults.embedding.model, or per job) so several models can be in use at
    # once. Only the endpoint stays global -- it is one shared bottleneck.
    embedding_api_url: str = "http://litellm:4000/v1"
    embedding_api_key: str = ""
    embed_meta_collection: str = "_collection_meta"
    rbac_acl_collection: str = "_rbac_acl"
    embed_batch_size: int = 32
    embed_retries: int = 3
    embed_concurrency: int = 2
    embed_rps: float = 0.0

    # Qdrant connections
    #
    # The Qdrant instances jobs may write to are declared in connections.yaml
    # next to the job catalog. Each api-key is stored encrypted;
    # connections_secret is the cleartext key the encryption is derived from.
    # See connections.crypto.
    connections_file: str = "/config/catalog/connections.yaml"
    connections_secret: str = ""

    # Source credentials
    #
    # `${env:QI_SECRET_<NAME>}` is answered from the process environment first and from
    # this encrypted store second. The values are encrypted with a key derived from
    # connections_secret, like the connection api-keys. See catalog.secret_store.
    secrets_file: str = "/config/catalog/secrets.yaml"

    # Connection registry (papaia Connect)
    #
    # `${connect:<account>}` is answered by the registry at connect_url, with a
    # token of the service account connect_client_id (client credentials at
    # connect_token_url). Empty connect_url: no registry, such references are
    # load errors. See catalog.connect_http.
    connect_url: str = ""
    connect_token_url: str = ""
    connect_client_id: str = "svc-rag-ingest"
    connect_client_secret: str = ""
    connect_service: str = "rag"
    connect_ca_file: str = ""
    connect_client_cert: str = ""
    connect_client_key: str = ""
    connect_timeout: float = 15.0

    # Job catalog
    #
    # The catalog lives in its own subdirectory of the config bundle, next to
    # connections.yaml and secrets.yaml; the bundle root holds the .env with the
    # REST token and every source credential. `jobs_file_legacy` is where the
    # catalog lived before that subdirectory existed; a deployment still
    # carrying it there keeps working. See catalog.location.
    jobs_file: str = "/config/catalog/jobs.yaml"
    jobs_file_legacy: str = "/config/jobs.yaml"
    jobs_reload_interval: int = 30

    # Tika
    tika_url: str = "http://qdrant-ingest-tika:9998"
    tika_timeout: float = 300.0
    tika_ocr_language: str = "deu+eng"
    tika_pdf_ocr_strategy: str = "auto"
    tika_sniff_unknown: bool = False
    min_chars_per_page: int = 100

    # Docling (optional second extractor, selected per job with extraction.engine)
    #
    # Empty url = not configured: a job that asks for docling is refused at load.
    # docling-serve converts layout, tables and reading order to markdown; the
    # ingester chunks that markdown itself, so no tokenizer is ever downloaded.
    docling_url: str = ""
    docling_api_key: str = ""
    docling_timeout: float = 900.0
    docling_poll_wait: float = 5.0
    docling_ocr_languages: str = "de,en"

    # Extraction limits and chunking
    max_file_bytes: int = 209_715_200
    sheet_rows: int = 40
    # ZIP archives (jobs with expand_archives): files listed, bytes unpacked and
    # unpacked size in relation to the archive. Beyond one, the archive is refused.
    archive_max_entries: int = Field(default=5000, ge=1)
    archive_max_bytes: int = Field(default=2_147_483_648, ge=1)
    archive_max_ratio: int = Field(default=100, ge=1)

    # Scheduling
    max_concurrent_jobs: int = 2
    timezone: str = "UTC"
    misfire_grace: int = 300
    cron_jitter: int = 30
    lock_timeout: float = 60.0
    run_history_limit: int = 200
    shutdown_grace: float = 30.0

    # Control plane
    rest_auth: str = "token"
    api_token: str = ""
    http_host: str = "0.0.0.0"
    http_port: int = 8300
    mcp_path: str = "/mcp"
    metrics_enabled: bool = True
    metrics_auth: bool = True
    log_level: str = "INFO"

    # OIDC (MCP transport)
    oidc_issuer: str = Field(default="", validation_alias="OIDC_ISSUER")
    oidc_audience: str = "mcp-qdrant-ingest"
    oidc_operator_role: str = "qdrant-ingest-operator"
    oidc_jwks_cache_ttl: int = 3600
    # Internal addresses for the signing keys, for a container without a route to
    # the public issuer URL. Only the prefixed names: a stack may define an
    # unprefixed OIDC_JWKS_URL for other services, with a certificate this
    # container may not trust, and that must not switch the feature on unasked.
    oidc_jwks_url: str = Field(default="", validation_alias="QI_OIDC_JWKS_URL")
    oidc_discovery_url: str = Field(default="", validation_alias="QI_OIDC_DISCOVERY_URL")

    # Data directories — fixed container paths, overridable for tests
    state_dir: str = "/data/state"
    cache_dir: str = "/data/cache"
    local_dir: str = "/data/local"

    # Change events
    #
    # Off while events_target_url is empty: no event is recorded at all. The
    # target gets `/<event type>` appended; events_secret is the signing key in
    # base64 (at least 32 bytes once decoded). See engine.changes.
    events_target_url: str = ""
    events_secret: str = ""
    # CloudEvents `source`; empty derives it from the target (see engine.changes).
    events_source: str = ""
    events_ca_file: str = ""
    events_timeout: float = 10.0
    # How long an event that cannot be delivered is retried before it expires.
    events_max_age: int = 259_200
