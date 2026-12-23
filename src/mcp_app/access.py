"""The standard operations ``describe_access`` and ``check_access``.

Both answer with the caller's own rights as this server enforces them. The
gate in :mod:`mcp_app.server` admits a token only with the operator role
(``QI_OIDC_OPERATOR_ROLE``, realm or client role), or with any role when that
setting is empty, and every tool then acts on every job. So the rights are the
same for every caller the gate admits:

- ``job``: ``read`` (``list_ingest_jobs``, ``get_ingest_job``,
  ``get_ingest_status``, ``list_ingest_runs``, ``get_ingest_run``) and
  ``write`` (``trigger_reindex``);
- ``collection``: ``read`` (``list_ingest_collections``), for the target
  collection of every enabled job.

No tool deletes, so ``delete`` is held on nothing. A caller without the role
(possible only where the gate is bypassed, such as an in-process call without
a token) holds nothing.

Only configured jobs and the collections enabled jobs write to count: an id
that is no job, or no such collection, is absent from ``describe_access`` and
not allowed in ``check_access``. Answers carry ids and rights only, never a
run, a path or a document. Neither operation calls Qdrant or the state
database: the ids come from the loaded job catalog.
"""
from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from catalog.schema import JobConfig

Right = Literal["read", "write", "delete"]
ResourceType = Literal["job", "collection"]
CHECK_MAX = 100

_RIGHTS: dict[ResourceType, tuple[Right, ...]] = {
    "job": ("read", "write"),
    "collection": ("read",),
}


class AccessResource(BaseModel):
    """One resource asked about in ``check_access``."""

    model_config = ConfigDict(extra="forbid")

    type: ResourceType
    id: str = Field(min_length=1, max_length=255)


def holds_rights(roles: Collection[str] | None, operator_role: str) -> bool:
    """Whether a caller with ``roles`` passes the gate's role check.

    ``None`` means no validated token is in scope: such a caller holds nothing.
    """
    if roles is None:
        return False
    return not operator_role or operator_role in roles


def _ids(jobs: Sequence[JobConfig]) -> dict[ResourceType, set[str]]:
    return {
        "job": {job.id for job in jobs},
        "collection": {job.target.collection for job in jobs if job.enabled},
    }


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def describe_access(entitled: bool, jobs: Sequence[JobConfig]) -> dict[str, Any]:
    """``{scopes, as_of}``: the jobs and collections the caller may act on."""
    scopes: list[dict[str, Any]] = []
    if entitled:
        ids = _ids(jobs)
        for resource_type, rights in _RIGHTS.items():
            if ids[resource_type]:
                scopes.append(
                    {
                        "resource_type": resource_type,
                        "ids_or_pattern": sorted(ids[resource_type]),
                        "rights": list(rights),
                    }
                )
    return {"scopes": scopes, "as_of": _now()}


def check_access(
    entitled: bool,
    jobs: Sequence[JobConfig],
    resources: Sequence[AccessResource],
    right: Right,
) -> dict[str, Any]:
    """``{results}``: for each asked resource, in order, whether the caller holds ``right``."""
    ids = _ids(jobs) if entitled else {"job": set(), "collection": set()}

    def allowed(resource: AccessResource) -> bool:
        return right in _RIGHTS[resource.type] and resource.id in ids[resource.type]

    return {
        "results": [
            {"type": r.type, "id": r.id, "allowed": allowed(r)} for r in resources
        ]
    }
