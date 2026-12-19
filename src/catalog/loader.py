"""Load, merge, and validate the job catalog.

The loader is transactional from the caller's perspective: it never raises on
bad input, it returns every problem as a named :class:`CatalogIssue`. The
engine decides what to do with a partially valid result — on a reload it keeps
the previous registry whenever ``errors`` is non-empty; at startup (when there
is no previous registry) it registers the valid jobs and surfaces the issues
under ``GET /v1/config``.
"""

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from apscheduler.triggers.cron import CronTrigger
from pydantic import ValidationError

from catalog.connect import connect_account, is_connect_ref
from catalog.named_sources import NamedSource, parse_named_sources, resolve_source_ref
from catalog.schema import JobConfig, LocalSource
from catalog.secrets import explain_missing
from config import Settings

# Sections of `defaults:` that are mixed under every job (job keys win).
_DEFAULTS_SECTIONS = frozenset(
    {"embedding", "chunking", "extraction", "filters", "schedule", "safety"}
)


@dataclass(frozen=True)
class CatalogIssue:
    """One named validation problem, attributable to a job and field."""

    job_id: str | None
    field: str
    message: str


@dataclass
class LoadResult:
    """Outcome of one catalog load attempt."""

    path: str
    jobs: list[JobConfig] = field(default_factory=list)
    errors: list[CatalogIssue] = field(default_factory=list)
    checksum: str | None = None
    # Named sources that validated, by name (see catalog.named_sources).
    sources: dict[str, NamedSource] = field(default_factory=dict)
    loaded_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def config_error(self) -> str | None:
        if not self.errors:
            return None
        first = self.errors[0]
        suffix = f" (+{len(self.errors) - 1} more)" if len(self.errors) > 1 else ""
        scope = f"job '{first.job_id}': " if first.job_id else ""
        return f"{scope}{first.field}: {first.message}{suffix}"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursive dict merge; override wins on every non-dict leaf."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _issue_from_validation_error(job_id: str | None, exc: ValidationError) -> list[CatalogIssue]:
    issues = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error["loc"]) or "<root>"
        issues.append(CatalogIssue(job_id=job_id, field=loc, message=error["msg"]))
    return issues


def _validate_schedule(job: JobConfig) -> list[CatalogIssue]:
    if job.schedule.cron is None:
        return []
    try:
        CronTrigger.from_crontab(job.schedule.cron)
    except ValueError as exc:
        return [CatalogIssue(job.id, "schedule.cron", f"invalid cron expression: {exc}")]
    return []


def _validate_secrets(
    job: JobConfig, environ: Mapping[str, str], registry_configured: bool | None
) -> list[CatalogIssue]:
    issues = []
    for field_name, env_name in job.source.secret_env_names().items():
        if is_connect_ref(env_name):
            # Fetched per run; what can be checked now is that a registry exists.
            if registry_configured is False:
                issues.append(
                    CatalogIssue(
                        job.id,
                        f"source.{field_name}",
                        f"references registry account '{connect_account(env_name)}', "
                        "but no connection registry is configured",
                    )
                )
            continue
        if not environ.get(env_name):
            issues.append(
                CatalogIssue(
                    job.id,
                    f"source.{field_name}",
                    explain_missing(env_name, environ)
                    or f"referenced environment variable '{env_name}' is not set",
                )
            )
    return issues


def _validate_embedding_model(job: JobConfig) -> list[CatalogIssue]:
    """An enabled job must resolve to an embedding model.

    There is no environment fallback any more: the model comes from the job or
    from ``defaults.embedding.model``, and one of the two has to be present.
    """
    if job.enabled and job.embedding.model is None:
        return [
            CatalogIssue(
                job.id,
                "embedding.model",
                "no embedding model set; add defaults.embedding.model or this job's "
                "embedding.model",
            )
        ]
    return []


def _validate_connection_ref(
    job: JobConfig, known_connections: set[str] | None
) -> list[CatalogIssue]:
    """The job's target connection must name a connection that resolved.

    Skipped when ``known_connections`` is ``None`` -- the engine reload always
    passes the resolved set; a bare :func:`load_catalog` in a unit test that does
    not care about connections opts out.
    """
    if known_connections is None:
        return []
    if job.target.connection not in known_connections:
        return [
            CatalogIssue(
                job.id,
                "target.connection",
                f"unknown connection '{job.target.connection}'; define it in "
                "connections.yaml",
            )
        ]
    return []


def _validate_local_path(job: JobConfig, settings: Settings) -> list[CatalogIssue]:
    if not isinstance(job.source, LocalSource):
        return []
    mount = os.path.normpath(settings.local_dir).replace("\\", "/").rstrip("/")
    normalized = os.path.normpath(job.source.path).replace("\\", "/")
    if normalized != mount and not normalized.startswith(mount + "/"):
        return [
            CatalogIssue(
                job.id,
                "source.path",
                f"local source paths must live under '{mount}' (got '{job.source.path}')",
            )
        ]
    return []


def _validate_extraction(job: JobConfig, settings: Settings) -> list[CatalogIssue]:
    if job.extraction.engine == "docling" and not settings.docling_url.strip():
        return [
            CatalogIssue(
                job.id,
                "extraction.engine",
                "extraction.engine is docling but QI_DOCLING_URL is not set",
            )
        ]
    return []


def _cross_job_issues(jobs: list[JobConfig], settings: Settings) -> list[CatalogIssue]:
    issues: list[CatalogIssue] = []

    seen_ids: set[str] = set()
    for job in jobs:
        if job.id in seen_ids:
            issues.append(CatalogIssue(job.id, "id", "duplicate job id"))
        seen_ids.add(job.id)

    system_collections = {settings.embed_meta_collection, settings.rbac_acl_collection}
    for job in jobs:
        if job.target.collection in system_collections:
            issues.append(
                CatalogIssue(
                    job.id,
                    "target.collection",
                    f"'{job.target.collection}' is a system collection and cannot be a target",
                )
            )

    # The remaining rules apply to enabled jobs only — a disabled job cannot
    # collide with anything at runtime.
    enabled = [job for job in jobs if job.enabled]

    labels_by_collection: dict[str, dict[str, str]] = {}
    for job in enabled:
        labels = labels_by_collection.setdefault(job.target.collection, {})
        other = labels.get(job.source.label)
        if other is not None:
            issues.append(
                CatalogIssue(
                    job.id,
                    "source.label",
                    f"label '{job.source.label}' already serves collection "
                    f"'{job.target.collection}' via job '{other}'; labels must be "
                    "unique per collection so `source` URIs stay disjoint",
                )
            )
        else:
            labels[job.source.label] = job.id

    model_by_collection: dict[str, tuple[str, str]] = {}
    for job in enabled:
        model = job.embedding.model
        if model is None:
            # Already flagged per-job by _validate_embedding_model; skip here so
            # the collection is not "claimed" by a job that cannot run.
            continue
        previous = model_by_collection.get(job.target.collection)
        if previous is not None and previous[0] != model:
            issues.append(
                CatalogIssue(
                    job.id,
                    "embedding.model",
                    f"collection '{job.target.collection}' is already served with model "
                    f"'{previous[0]}' by job '{previous[1]}'; one embedding model per "
                    "collection",
                )
            )
        elif previous is None:
            model_by_collection[job.target.collection] = (model, job.id)

    # A collection lives in exactly one Qdrant, so every enabled job serving it
    # must name the same connection. This is also what keeps the per-collection
    # run lock meaningful.
    connection_by_collection: dict[str, tuple[str, str]] = {}
    for job in enabled:
        connection = job.target.connection
        previous = connection_by_collection.get(job.target.collection)
        if previous is not None and previous[0] != connection:
            issues.append(
                CatalogIssue(
                    job.id,
                    "target.connection",
                    f"collection '{job.target.collection}' is already served over "
                    f"connection '{previous[0]}' by job '{previous[1]}'; one connection "
                    "per collection",
                )
            )
        elif previous is None:
            connection_by_collection[job.target.collection] = (connection, job.id)

    # Hybrid retrieval is a property of the collection (its sparse vector is
    # declared when it is created), so its jobs must agree on it.
    hybrid_by_collection: dict[str, tuple[bool, str]] = {}
    for job in enabled:
        hybrid = job.target.hybrid
        previous_hybrid = hybrid_by_collection.get(job.target.collection)
        if previous_hybrid is not None and previous_hybrid[0] != hybrid:
            issues.append(
                CatalogIssue(
                    job.id,
                    "target.hybrid",
                    f"collection '{job.target.collection}' is served with hybrid: "
                    f"{str(previous_hybrid[0]).lower()} by job '{previous_hybrid[1]}'; "
                    "every job of a collection must set the same value",
                )
            )
        elif previous_hybrid is None:
            hybrid_by_collection[job.target.collection] = (hybrid, job.id)

    return issues


def load_catalog(
    path: str | Path,
    settings: Settings,
    environ: Mapping[str, str] | None = None,
    *,
    known_connections: set[str] | None = None,
    registry_configured: bool | None = None,
) -> LoadResult:
    """Parse ``jobs.yaml`` and return jobs plus every validation problem.

    ``known_connections`` is the set of connection names that resolved from
    ``connections.yaml``. When given, every job's ``target.connection`` is
    checked against it; when ``None`` that check is skipped (a unit-test
    convenience -- the engine always passes the real set).
    ``registry_configured`` works the same way for ``${connect:...}``
    references: ``False`` makes each of them a load error.
    """
    env = os.environ if environ is None else environ
    file_path = Path(path)
    result = LoadResult(path=str(file_path))

    if not file_path.is_file():
        result.errors.append(CatalogIssue(None, "jobs_file", "jobs.yaml not found"))
        return result

    try:
        raw_bytes = file_path.read_bytes()
    except OSError as exc:
        result.errors.append(CatalogIssue(None, "jobs_file", f"unreadable: {exc}"))
        return result

    return _validate_document(
        result, raw_bytes, settings, env, known_connections, registry_configured
    )


def load_catalog_bytes(
    raw: bytes | str,
    settings: Settings,
    environ: Mapping[str, str] | None = None,
    *,
    known_connections: set[str] | None = None,
    registry_configured: bool | None = None,
    path: str = "<candidate>",
) -> LoadResult:
    """Validate catalog text that is not on disk, exactly as :func:`load_catalog` would.

    This is what lets a client ask "would this file load?" without writing it: the same
    parse, the same per-job and cross-job rules, the same secret and connection checks.
    """
    env = os.environ if environ is None else environ
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    return _validate_document(
        LoadResult(path=path), raw_bytes, settings, env, known_connections, registry_configured
    )


def _validate_document(
    result: LoadResult,
    raw_bytes: bytes,
    settings: Settings,
    env: Mapping[str, str],
    known_connections: set[str] | None,
    registry_configured: bool | None = None,
) -> LoadResult:
    result.checksum = hashlib.sha256(raw_bytes).hexdigest()

    try:
        document = yaml.safe_load(raw_bytes)
    except yaml.YAMLError as exc:
        result.errors.append(CatalogIssue(None, "jobs_file", f"invalid YAML: {exc}"))
        return result

    if document is None:
        document = {}
    if not isinstance(document, dict):
        result.errors.append(CatalogIssue(None, "jobs_file", "top level must be a mapping"))
        return result

    version = document.get("version")
    if version != 1:
        result.errors.append(
            CatalogIssue(None, "version", f"unsupported catalog version {version!r}; expected 1")
        )
        return result

    defaults = document.get("defaults") or {}
    if not isinstance(defaults, dict):
        result.errors.append(CatalogIssue(None, "defaults", "defaults must be a mapping"))
        return result
    unknown_sections = set(defaults) - _DEFAULTS_SECTIONS
    if unknown_sections:
        result.errors.append(
            CatalogIssue(
                None,
                "defaults",
                "unsupported defaults sections: " + ", ".join(sorted(unknown_sections)),
            )
        )

    named, source_issues = parse_named_sources(document.get("sources"))
    result.sources = named
    result.errors.extend(CatalogIssue(None, issue.field, issue.message) for issue in source_issues)

    raw_jobs = document.get("jobs") or []
    if not isinstance(raw_jobs, list):
        result.errors.append(CatalogIssue(None, "jobs", "jobs must be a list"))
        return result

    for index, raw_job in enumerate(raw_jobs):
        if not isinstance(raw_job, dict):
            result.errors.append(CatalogIssue(None, f"jobs[{index}]", "job must be a mapping"))
            continue
        job_id = raw_job.get("id") if isinstance(raw_job.get("id"), str) else None
        known_defaults = {key: defaults[key] for key in defaults if key in _DEFAULTS_SECTIONS}
        raw_job, ref_issues = resolve_source_ref(raw_job, named)
        if ref_issues:
            result.errors.extend(
                CatalogIssue(job_id or f"jobs[{index}]", issue.field, issue.message)
                for issue in ref_issues
            )
            continue
        merged = _deep_merge(known_defaults, raw_job)
        try:
            job = JobConfig.model_validate(merged)
        except ValidationError as exc:
            result.errors.extend(_issue_from_validation_error(job_id or f"jobs[{index}]", exc))
            continue
        result.errors.extend(_validate_schedule(job))
        result.errors.extend(_validate_secrets(job, env, registry_configured))
        result.errors.extend(_validate_local_path(job, settings))
        result.errors.extend(_validate_extraction(job, settings))
        result.errors.extend(_validate_embedding_model(job))
        result.errors.extend(_validate_connection_ref(job, known_connections))
        result.jobs.append(job)

    result.errors.extend(_cross_job_issues(result.jobs, settings))

    if result.errors:
        # Transactional contract: a catalog with errors registers nothing by
        # itself; the caller decides whether to keep a previous registry or
        # (at startup) to accept the subset that validated cleanly.
        failed_ids = {issue.job_id for issue in result.errors}
        result.jobs = [job for job in result.jobs if job.id not in failed_ids]

    return result
