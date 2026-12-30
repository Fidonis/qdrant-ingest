"""REST routes for quality flags, review decisions and the block list.

Sources travel in the body or the query, never in the path: they contain slashes.
"""

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from engine.curation import UnknownSourceError
from engine.service import JobEngine, UnknownJobError

Source = str


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[Source] = Field(min_length=1, max_length=500)
    decision: Literal["approve", "reject"]
    # Who decided, as the client knows the person; stored with the decision.
    by: str | None = Field(default=None, max_length=200)
    reason: str | None = Field(default=None, max_length=500)


class BlockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[Source] = Field(min_length=1, max_length=500)
    by: str | None = Field(default=None, max_length=200)
    reason: str | None = Field(default=None, max_length=500)


def register_curation_routes(router: APIRouter, engine: JobEngine) -> None:
    def _call(action: Any) -> Any:
        try:
            return action()
        except UnknownJobError as exc:
            raise HTTPException(status_code=404, detail=f"unknown job '{exc}'") from exc
        except UnknownSourceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/jobs/{job_id}/quality")
    def job_quality(
        job_id: str,
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        result: dict[str, Any] = _call(
            lambda: engine.curation.quality(job_id, limit=limit, offset=offset)
        )
        return result

    @router.get("/jobs/{job_id}/duplicates")
    def job_duplicates(
        job_id: str,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        """Texts of the job that the collection holds more than once."""
        result: dict[str, Any] = _call(
            lambda: engine.curation.duplicates(job_id, limit=limit, offset=offset)
        )
        return result

    @router.post("/jobs/{job_id}/review")
    def review_documents(job_id: str, body: ReviewRequest) -> dict[str, Any]:
        result: dict[str, Any] = _call(
            lambda: engine.curation.review(
                job_id, body.sources, body.decision, by=body.by, reason=body.reason
            )
        )
        return result

    @router.get("/jobs/{job_id}/blocks")
    def list_blocks(job_id: str) -> dict[str, Any]:
        items = _call(lambda: engine.curation.blocks(job_id))
        return {"items": items}

    @router.post("/jobs/{job_id}/blocks")
    def block_documents(job_id: str, body: BlockRequest) -> dict[str, Any]:
        result: dict[str, Any] = _call(
            lambda: engine.curation.block(job_id, body.sources, reason=body.reason, by=body.by)
        )
        return result

    @router.delete("/jobs/{job_id}/blocks")
    def unblock_document(job_id: str, source: str = Query(min_length=1)) -> dict[str, Any]:
        if not _call(lambda: engine.curation.unblock(job_id, source)):
            raise HTTPException(status_code=404, detail=f"'{source}' is not blocked")
        return {"unblocked": source}

    @router.get("/outbox")
    def change_outbox() -> dict[str, Any]:
        """Change events waiting for delivery, and the ones that failed."""
        return engine.outbox_status()
