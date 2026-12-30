"""The MCP tool surface.

Deliberately non-destructive: no orphan cleanup, no collection deletion, no
run cancellation. An assistant should be able to *trigger* a reindex, never
to destroy an index. ``trigger_reindex`` may additionally only pick a mode
that is no more destructive than the configured one — see
:func:`resolve_trigger_mode`.

Every tool is a declared operation (:mod:`mcp_app.operations`): its input is
checked against the declared schema before it runs. The standard operations
``describe_access`` and ``check_access`` answer with the caller's own rights
(:mod:`mcp_app.access`).
"""

import logging
from collections.abc import Callable, Collection
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from pydantic import Field

from catalog.schema import JobConfig
from config import Settings
from engine.locks import RunRejectedError
from engine.runner import Mode
from engine.service import JobEngine, UnknownJobError
from mcp_app import access
from mcp_app.operations import OPERATIONS, declared_tool

logger = logging.getLogger("mcp.tools")

RequestedMode = Literal["full", "append", "upsert"]

# The key under which the gate (mcp_app.server) leaves the validated claims in
# the request scope state.
STATE_CLAIMS = "oidc_claims"
DEFAULT_OPERATOR_ROLE: str = Settings.model_fields["oidc_operator_role"].default

# How destructive a mode is. A tool caller may never move *up* this ladder
# beyond what the job itself is configured for.
_DESTRUCTIVENESS: dict[str, int] = {"append": 0, "upsert": 1, "full": 2}


class ModeNotAllowedError(Exception):
    """The requested mode is more destructive than the job permits."""


def resolve_trigger_mode(job: JobConfig, requested: RequestedMode | None) -> Mode:
    """Which mode an MCP-triggered run may actually use.

    - ``append`` is always allowed (it never updates and never deletes).
    - ``upsert`` requires the job to be configured as ``upsert`` or ``full``.
    - ``full`` additionally requires ``mcp_allow_full: true``, and is never
      granted for jobs whose full scope is the whole collection.
    """
    if requested is None:
        # No explicit request: run what the job is configured for, unless
        # that is a full run the operator has not opened up.
        if job.mode == "full" and not _full_allowed(job):
            return "upsert"
        return job.mode
    if requested == "full":
        if not _full_allowed(job):
            raise ModeNotAllowedError(
                f"job '{job.id}' does not allow full reindexing over MCP "
                "(set mcp_allow_full: true, and full_scope must not be 'collection')"
            )
        return "full"
    if _DESTRUCTIVENESS[requested] > _DESTRUCTIVENESS[job.mode]:
        raise ModeNotAllowedError(
            f"job '{job.id}' is configured as '{job.mode}'; "
            f"'{requested}' would be more destructive"
        )
    return requested


def _full_allowed(job: JobConfig) -> bool:
    return job.mcp_allow_full and job.full_scope != "collection"


def caller_roles() -> Collection[str] | None:
    """The roles of the token the gate validated for this request.

    ``None`` when no validated token is in scope, as for an in-process call.
    """
    try:
        request = get_http_request()
    except RuntimeError:
        return None
    claims = getattr(request.state, STATE_CLAIMS, None)
    roles = getattr(claims, "all_roles", None)
    return set(roles) if isinstance(roles, set) else None


def register_tools(
    mcp: FastMCP,
    engine: JobEngine,
    operator_role: str = DEFAULT_OPERATOR_ROLE,
    roles: Callable[[], Collection[str] | None] = caller_roles,
) -> None:
    """Register every declared tool against the shared JobEngine.

    ``operator_role`` is the role the gate demands; ``roles`` returns the
    caller's roles, both only for the answers of the standard operations.
    """

    def _job(job_id: str) -> JobConfig:
        try:
            return engine.get_job(job_id)
        except UnknownJobError as exc:
            raise ValueError(f"unknown job '{job_id}'") from exc

    def list_ingest_jobs() -> dict[str, Any]:
        """List the configured ingestion jobs with their schedule and last run."""
        jobs = [engine.job_summary(job) for job in engine.jobs()]
        return {"jobs": jobs, "count": len(jobs)}

    def get_ingest_job(job_id: str) -> dict[str, Any]:
        """Return one job's resolved configuration (secrets redacted) and recent runs.

        Args:
            job_id: the id of the job as listed by list_ingest_jobs.
        """
        return engine.job_detail(_job(job_id))

    def trigger_reindex(job_id: str, mode: RequestedMode | None = None) -> dict[str, Any]:
        """Start an ingestion run for a job.

        Args:
            job_id: the job to run.
            mode: optional override. 'append' is always permitted; 'upsert'
                requires the job to be an upsert or full job; 'full' requires
                the job to opt in via mcp_allow_full.
        """
        job = _job(job_id)
        try:
            effective = resolve_trigger_mode(job, mode)
        except ModeNotAllowedError as exc:
            logger.warning("MCP.deny trigger_reindex job=%s mode=%s: %s", job_id, mode, exc)
            return {"status": "mode_not_allowed", "job_id": job_id, "detail": str(exc)}
        try:
            result = engine.trigger_run(job_id, "manual_mcp", mode=effective)
        except RunRejectedError as exc:
            return {
                "status": "already_running",
                "job_id": job_id,
                "run_id": exc.active_run_id,
            }
        return {
            "status": "started",
            "job_id": job_id,
            "mode": effective,
            "run_id": result["run_id"],
        }

    def get_ingest_status(job_id: str | None = None) -> dict[str, Any]:
        """Return the service health plus per-job status.

        Args:
            job_id: optional; restrict the report to a single job.
        """
        jobs = [_job(job_id)] if job_id else engine.jobs()
        return {
            "health": engine.health(),
            "jobs": [engine.job_summary(job) for job in jobs],
        }

    def list_ingest_runs(job_id: str | None = None, limit: int = 10) -> dict[str, Any]:
        """List recent ingestion runs, newest first.

        Args:
            job_id: optional; restrict to a single job.
            limit: how many runs to return (1-100).
        """
        bounded = max(1, min(limit, 100))
        runs = engine.list_runs(job_id=job_id, limit=bounded)
        return {"runs": [run.as_dict() for run in runs], "count": len(runs)}

    def get_ingest_run(run_id: str) -> dict[str, Any]:
        """Return one run with its counters and event log.

        Args:
            run_id: the run id returned by trigger_reindex or list_ingest_runs.
        """
        detail = engine.run_detail(run_id)
        if detail is None:
            raise ValueError(f"unknown run '{run_id}'")
        return detail

    def list_ingest_collections() -> dict[str, Any]:
        """List the target collections with point counts and embedding metadata."""
        collections = engine.collections()
        return {"collections": collections, "count": len(collections)}

    def reload_ingest_config() -> dict[str, Any]:
        """Re-read connections.yaml and jobs.yaml and report validation errors
        without restarting.

        A repeated call is harmless: it reads the same files again.
        """
        engine.reload_connections()
        return engine.config_info()

    # ── standard operations: the caller's own rights ─────────────────────────

    def describe_access() -> dict[str, Any]:
        """Describe your own rights on this server: the jobs you may read and run
        (trigger_reindex) and the collections you may list. Ids and rights only.
        """
        entitled = access.holds_rights(roles(), operator_role)
        return access.describe_access(entitled, engine.jobs())

    def check_access(
        resources: Annotated[
            list[access.AccessResource], Field(min_length=1, max_length=access.CHECK_MAX)
        ],
        right: access.Right,
    ) -> dict[str, Any]:
        """Check one right (read, write or delete) on up to 100 resources, each
        {type, id} with type 'job' (id = job id) or 'collection' (id = collection
        name): allowed or not for each, in the asked order. Without side effects.
        """
        entitled = access.holds_rights(roles(), operator_role)
        return access.check_access(entitled, engine.jobs(), resources, right)

    tools: list[Callable[..., dict[str, Any]]] = [
        list_ingest_jobs,
        get_ingest_job,
        trigger_reindex,
        get_ingest_status,
        list_ingest_runs,
        get_ingest_run,
        list_ingest_collections,
        reload_ingest_config,
        describe_access,
        check_access,
    ]
    missing = set(OPERATIONS) - {fn.__name__ for fn in tools}
    if missing:  # pragma: no cover - a declared operation without a tool is a bug
        raise RuntimeError(f"declared operations without a tool: {sorted(missing)}")
    for fn in tools:
        mcp.add_tool(declared_tool(fn))
