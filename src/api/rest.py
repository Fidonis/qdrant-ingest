"""REST routes — thin adapters over the JobEngine, no logic of their own."""

import json
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from starlette.routing import Route

from api.auth import check_bearer
from api.curation import register_curation_routes
from api.metrics import Metrics
from api.models import ChunkPreviewRequest, RunRequest, SandboxRequest, ValidateRequest
from config import APP_NAME, APP_VERSION, Settings
from engine.locks import RunRejectedError
from engine.service import JobEngine, JobStillActiveError, UnknownJobError
from engine.tuning import TuningError, TuningService, UnknownSandboxError


def create_app(
    settings: Settings,
    engine: JobEngine,
    metrics: Metrics,
    mcp_app: Any | None = None,
) -> FastAPI:
    # The mounted MCP sub-app owns a session manager that must start and stop
    # with the parent process, so its lifespan becomes the app's lifespan.
    lifespan = getattr(mcp_app, "lifespan", None) if mcp_app is not None else None
    app = FastAPI(
        title=APP_NAME,
        version=APP_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    def require_token(request: Request) -> None:
        check_bearer(request, settings)

    v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_token)])

    # ── free surface ─────────────────────────────────────────────────────────

    @app.get("/health")
    def health() -> Response:
        # Always 200 while the process can serve: a degraded container must
        # not be restart-looped by its healthcheck.
        return Response(
            content=json.dumps(engine.health()),
            media_type="application/json",
            status_code=200,
        )

    @app.get("/metrics")
    def metrics_endpoint(request: Request) -> Response:
        if not settings.metrics_enabled:
            raise HTTPException(status_code=404, detail="metrics disabled")
        if settings.metrics_auth:
            check_bearer(request, settings)
        metrics.jobs_loaded.set(len(engine.jobs()))
        return Response(content=metrics.render(), media_type="text/plain; version=0.0.4")

    # ── jobs ─────────────────────────────────────────────────────────────────

    def _job_or_404(job_id: str) -> Any:
        try:
            return engine.get_job(job_id)
        except UnknownJobError as exc:
            raise HTTPException(status_code=404, detail=f"unknown job '{job_id}'") from exc

    @v1.get("/jobs")
    def list_jobs() -> list[dict[str, Any]]:
        return [engine.job_summary(job) for job in engine.jobs()]

    @v1.get("/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        job = _job_or_404(job_id)
        return engine.job_detail(job)

    @v1.get("/jobs/{job_id}/rights")
    def job_rights(job_id: str) -> dict[str, Any]:
        job = _job_or_404(job_id)
        rights = engine.job_rights(job)
        if rights is None:
            detail = (
                f"job '{job_id}' has no rights provider"
                if job.rights_provider is None
                else f"job '{job_id}' has not derived its rights yet"
            )
            raise HTTPException(status_code=404, detail=detail)
        return rights

    @v1.post("/jobs/{job_id}/run", status_code=202)
    def run_job(job_id: str, body: RunRequest | None = None) -> dict[str, Any]:
        job = _job_or_404(job_id)
        request = body or RunRequest()
        if not request.delete_vanished and (request.mode or job.mode) != "upsert":
            # Only an upsert run has a deletion phase to skip; accepting the flag
            # for another mode would promise something that cannot be checked.
            raise HTTPException(
                status_code=422,
                detail="delete_vanished: false is only valid for mode 'upsert'",
            )
        try:
            return engine.trigger_run(
                job_id,
                "manual_rest",
                mode=request.mode,
                full_scope=request.full_scope,
                dry_run=request.dry_run,
                skip_sync=request.skip_sync,
                force=request.force,
                queue=request.queue,
                delete_vanished=request.delete_vanished,
            )
        except RunRejectedError as exc:
            raise HTTPException(
                status_code=409,
                detail={"error": "already_running", "run_id": exc.active_run_id},
            ) from exc

    @v1.post("/jobs/{job_id}/pause")
    def pause_job(job_id: str) -> dict[str, Any]:
        _job_or_404(job_id)
        engine.pause_job(job_id)
        return {"enabled": False}

    @v1.post("/jobs/{job_id}/resume")
    def resume_job(job_id: str) -> dict[str, Any]:
        _job_or_404(job_id)
        engine.resume_job(job_id)
        return {"enabled": True}

    @v1.get("/jobs/{job_id}/preview")
    def preview_job(
        job_id: str, limit: int = Query(default=50, ge=1, le=1000)
    ) -> dict[str, Any]:
        _job_or_404(job_id)
        entries = engine.preview(job_id, limit)
        return {"files": entries, "count": len(entries)}

    @v1.get("/jobs/{job_id}/documents")
    def job_documents(
        job_id: str,
        status: str | None = None,
        q: str | None = Query(default=None, max_length=200),
        run_id: str | None = None,
        order: str = "path",
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        _job_or_404(job_id)
        try:
            return engine.documents(
                job_id,
                status=status,
                query=q or None,
                run_id=run_id,
                order=order,
                limit=limit,
                offset=offset,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ── tuning: chunk preview and sandboxes ──────────────────────────────────

    def _tuning() -> TuningService:
        if engine.tuning is None:
            raise HTTPException(status_code=404, detail="tuning is not available")
        return engine.tuning

    @v1.post("/jobs/{job_id}/chunk-preview")
    def chunk_preview(job_id: str, body: ChunkPreviewRequest | None = None) -> dict[str, Any]:
        job = _job_or_404(job_id)
        request = body or ChunkPreviewRequest()
        try:
            return _tuning().preview(
                job,
                files=request.files,
                sample=request.sample,
                chunking=request.chunking.overrides() if request.chunking else None,
                extraction=request.extraction.overrides() if request.extraction else None,
                max_chunks=request.max_chunks,
            )
        except TuningError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @v1.post("/sandbox", status_code=202)
    def create_sandbox(body: SandboxRequest) -> dict[str, Any]:
        job = _job_or_404(body.job_id)
        try:
            return _tuning().create_sandbox(
                job,
                files=body.files,
                sample=body.sample,
                chunking=body.chunking.overrides() if body.chunking else None,
                extraction=body.extraction.overrides() if body.extraction else None,
                ttl_seconds=body.ttl_seconds,
                readers=body.readers.model_dump() if body.readers else None,
            )
        except TuningError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @v1.get("/sandbox")
    def list_sandboxes() -> list[dict[str, Any]]:
        return _tuning().list_sandboxes()

    @v1.get("/sandbox/{sandbox_id}")
    def get_sandbox(sandbox_id: str) -> dict[str, Any]:
        try:
            return _tuning().get_sandbox(sandbox_id)
        except UnknownSandboxError as exc:
            raise HTTPException(status_code=404, detail=f"unknown sandbox '{sandbox_id}'") from exc

    @v1.delete("/sandbox/{sandbox_id}")
    def delete_sandbox(sandbox_id: str) -> dict[str, Any]:
        try:
            _tuning().delete_sandbox(sandbox_id)
        except UnknownSandboxError as exc:
            raise HTTPException(status_code=404, detail=f"unknown sandbox '{sandbox_id}'") from exc
        return {"deleted": sandbox_id}

    # ── runs ─────────────────────────────────────────────────────────────────

    @v1.delete("/jobs/{job_id}/runs")
    def delete_job_runs(
        job_id: str,
        since: str | None = None,
        until: str | None = None,
        dry_run: bool = False,
        confirm: bool = False,
    ) -> dict[str, Any]:
        # The job need not be in the catalog (no _job_or_404): the history of a job that
        # was removed is what is left to clean up. DELETE /runs/{id} cancels, it deletes nothing.
        if not (confirm or dry_run):
            raise HTTPException(
                status_code=400, detail="pass ?confirm=true to delete, or ?dry_run=true to count"
            )
        try:
            return engine.delete_runs(
                job_id, since=since or None, until=until or None, dry_run=dry_run
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @v1.get("/runs")
    def list_runs(
        job_id: str | None = None,
        status: str | None = None,
        limit: int = Query(default=50, ge=1, le=1000),
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            run.as_dict()
            for run in engine.list_runs(job_id=job_id, status=status, limit=limit, since=since)
        ]

    @v1.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        detail = engine.run_detail(run_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"unknown run '{run_id}'")
        return detail

    @v1.delete("/runs/{run_id}", status_code=202)
    def cancel_run(run_id: str) -> dict[str, Any]:
        if not engine.request_abort(run_id):
            raise HTTPException(
                status_code=409, detail="run is not running (or unknown)"
            )
        return {"aborting": run_id}

    # ── collections / config / orphans ───────────────────────────────────────

    @v1.get("/collections")
    def list_collections() -> list[dict[str, Any]]:
        return engine.collections()

    @v1.get("/sources")
    def list_sources() -> list[dict[str, Any]]:
        return engine.named_sources()

    @v1.get("/config")
    def get_config() -> dict[str, Any]:
        return engine.config_info()

    @v1.post("/config/reload")
    def reload_config() -> dict[str, Any]:
        engine.reload_connections()
        return engine.config_info()

    @v1.post("/config/validate")
    def validate_config(body: ValidateRequest) -> dict[str, Any]:
        # Read-only: nothing is written and the running catalog is not touched.
        return engine.validate_catalog(body.raw)

    @v1.get("/orphans")
    def list_orphans() -> list[dict[str, Any]]:
        return engine.orphans()

    @v1.delete("/orphans/{job_id}")
    def delete_orphan(job_id: str, confirm: bool = False) -> dict[str, int]:
        if not confirm:
            raise HTTPException(status_code=400, detail="pass ?confirm=true to delete")
        try:
            return engine.delete_orphan(job_id)
        except JobStillActiveError as exc:
            raise HTTPException(
                status_code=409, detail=f"job '{job_id}' is still in the catalog"
            ) from exc

    register_curation_routes(v1, engine)
    app.include_router(v1)
    if mcp_app is not None:
        # An exact route, not a mount. A Mount matches only paths *below* its
        # mount point, so the configured path itself falls through to the
        # router's redirect_slashes handling and is answered with a 307 to the
        # trailing-slash form. MCP clients that guard against SSRF refuse to
        # follow a redirect whose target resolves to a private address, and
        # abort before sending their bearer token -- the session then never
        # starts. Route matches the path exactly, for every method the
        # streamable-HTTP transport uses (GET, POST and DELETE), and hands the
        # scope on untouched, so the MCP app sees the path it was built with.
        app.router.routes.append(Route(settings.mcp_path, mcp_app))
    return app
