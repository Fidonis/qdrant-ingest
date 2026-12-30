"""What becomes searchable: quality flags, review decisions and the block list.

The REST routes in api.curation call this; the runner reads the same state
(see engine.runner). Every change here acts on the index at once: a blocked
document's points are deleted now, not at the next run.
"""

from collections.abc import Callable
from typing import Any, Literal

from catalog.schema import JobConfig
from state import StateStore
from store import QdrantWriter

Decision = Literal["approve", "reject"]
# Called with (job, sources) for documents whose points were just removed.
RemovedHook = Callable[[JobConfig, list[tuple[str, str]]], None]


class UnknownSourceError(ValueError):
    """A source that is neither tracked by the job nor below its source prefix."""


class Curation:
    def __init__(
        self,
        state: StateStore,
        job_of: Callable[[str], JobConfig],
        writer_of: Callable[[JobConfig], QdrantWriter],
        on_removed: RemovedHook | None = None,
    ) -> None:
        self._state = state
        self._job_of = job_of
        self._writer_of = writer_of
        self._on_removed = on_removed

    def _checked(self, job: JobConfig, sources: list[str]) -> list[str]:
        unique = list(dict.fromkeys(sources))
        prefix = job.source_prefix()
        for source in unique:
            known = self._state.get_document(job.id, source) is not None
            if not known and not source.startswith(prefix):
                raise UnknownSourceError(f"'{source}' is no document of job '{job.id}'")
        return unique

    # ── quality ──────────────────────────────────────────────────────────────

    def quality(self, job_id: str, *, limit: int, offset: int) -> dict[str, Any]:
        self._job_of(job_id)
        total, items = self._state.list_quality(job_id, limit, offset)
        return {"total": total, "items": items}

    def duplicates(self, job_id: str, *, limit: int, offset: int) -> dict[str, Any]:
        """Documents of the job whose text is in the collection more than once."""
        job = self._job_of(job_id)
        total, items = self._state.list_duplicates(
            job.id, job.target.collection, limit, offset
        )
        return {"total": total, "items": items}

    # ── review ───────────────────────────────────────────────────────────────

    def review(
        self,
        job_id: str,
        sources: list[str],
        decision: Decision,
        *,
        by: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Approve documents (the next run indexes them) or reject them (blocked)."""
        job = self._job_of(job_id)
        checked = self._checked(job, sources)
        if decision == "approve":
            return {"approved": self._state.approve_documents(job.id, checked, by)}
        result = self.block(job_id, checked, reason=reason or "rejected in review", by=by)
        return {"rejected": result["blocked"], "removed": result["removed"]}

    # ── block list ───────────────────────────────────────────────────────────

    def block(
        self,
        job_id: str,
        sources: list[str],
        *,
        reason: str | None = None,
        by: str | None = None,
    ) -> dict[str, Any]:
        """Take documents out of the index and keep every run from bringing them back.

        The points of each document and of its embedded documents are deleted now;
        the state forgets them, so unblocking later indexes them as new.
        """
        job = self._job_of(job_id)
        checked = self._checked(job, sources)
        writer = self._writer_of(job)
        collection = job.target.collection
        present = collection in writer.collection_names()
        removed: list[tuple[str, str]] = []
        # While the collection is rebuilt, what is searched is described by the
        # parked rows and the state holds only what the run has reached.
        parked = {row.source: row for row in self._state.parked_documents(job.id)}
        for source in checked:
            tracked = [
                each
                for each in sorted(self._state.list_sources(job.id) | parked.keys())
                if each == source or each.startswith(source + "!")
            ]
            indexed = []
            for each in tracked:
                row = parked.get(each) or self._state.get_document(job.id, each)
                if row is not None and row.status == "indexed":
                    indexed.append((each, row.content_sha))
            if present:
                for each in {source, *tracked}:
                    writer.delete_by_source(collection, job.id, each)
            self._state.block_document(job.id, source, reason, by)
            if parked and collection in writer.collection_names():
                # The rebuilt points may have replaced the ones deleted above before
                # the block was recorded; from now on the switch leaves them out.
                for each in {source, *tracked}:
                    writer.delete_by_source(collection, job.id, each)
            removed.extend(indexed)
        if removed and self._on_removed is not None:
            self._on_removed(job, removed)
        return {"blocked": len(checked), "removed": len(removed)}

    def unblock(self, job_id: str, source: str) -> bool:
        job = self._job_of(job_id)
        return self._state.unblock_document(job.id, source)

    def blocks(self, job_id: str) -> list[dict[str, Any]]:
        job = self._job_of(job_id)
        return self._state.list_blocks(job.id)
