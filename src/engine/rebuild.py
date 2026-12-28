"""Rebuilding a collection next to the one that is searched.

Another embedding model, another dimension or a sparse vector switched on or off
needs a new collection: Qdrant cannot change these of an existing one. A full run
with ``full_scope: collection`` therefore builds the new points in a staging
collection. The searched one stays as it is until every document is embedded, and
a run that fails or is stopped only removes the staging collection. So does a run
that is not forced and would lose searched documents because they failed.

The switch keeps the collection's name, because grants, the metadata record and
every reader address it by that name (a Qdrant alias would not show up where they
list collections). It creates the collection anew and copies the finished points,
vectors included, so it embeds nothing and takes seconds to minutes. Only during
this copy is a search incomplete.

The metadata record of the staging collection says how far a rebuild got:

- not ready: the build was cut short; staging is removed, nothing else changed;
- ready: the switch had begun; it is done again from the start until it succeeds.

The state follows the same steps. The rows of the searched collection are parked
while the run writes rows for the staging one, and come back if it is given up.
"""

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from catalog.schema import JobConfig
from engine.changes import ChangeRecorder
from state import RunRow, StateStore
from store import QdrantWriter, StagedWriter

log = logging.getLogger("engine.rebuild")

STAGING_PREFIX = "_rebuild_"
# The field of the meta record that marks (and describes) a staging collection.
REBUILD_FIELD = "rebuild"

JobOf = Callable[[str], JobConfig | None]


def staging_collection(collection: str) -> str:
    """One name per collection, so a rebuild always finds what an earlier one left."""
    return STAGING_PREFIX + hashlib.sha256(collection.encode("utf-8")).hexdigest()[:16]


def is_covered(source: str, blocked: set[str]) -> bool:
    """Whether ``source`` or the document it is embedded in is in ``blocked``."""
    if source in blocked:
        return True
    end = source.find("!")
    while end != -1:
        if source[:end] in blocked:
            return True
        end = source.find("!", end + 1)
    return False


class Rebuilds:
    def __init__(self, state: StateStore, changes_of: Callable[[], ChangeRecorder]) -> None:
        self._state = state
        self._changes_of = changes_of
        self._registry_lock = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}
        # Rebuilds of running runs that have not begun to switch, per run id.
        self._building: dict[str, tuple[QdrantWriter, str]] = {}

    def _lock(self, collection: str) -> threading.RLock:
        with self._registry_lock:
            return self._locks.setdefault(collection, threading.RLock())

    # ── building ─────────────────────────────────────────────────────────────

    def needed(
        self, writer: QdrantWriter, collection: str, vector_dim: int, model: str, *, hybrid: bool
    ) -> bool:
        """Whether the existing collection cannot take the new points as it is."""
        if collection not in writer.collection_names():
            return False
        meta = writer.read_meta(collection) or {}
        return (
            meta.get("embedding_model") != model
            or writer.collection_dimension(collection) != vector_dim
            or writer.has_sparse_vector(collection) != hybrid
        )

    def begin(
        self, writer: QdrantWriter, job: JobConfig, run: RunRow, model: str, vector_dim: int
    ) -> StagedWriter:
        """An empty staging collection, and the writer that fills it."""
        collection = job.target.collection
        staging = staging_collection(collection)
        if job.target.hybrid:
            writer.check_hybrid_support()
        with self._lock(collection):
            # First, so a crash at any later point leaves a trace to clean up by. The
            # fields of the searched collection, its data class above all, hold here too.
            writer.write_meta_record(
                staging,
                {
                    **(writer.read_meta(collection) or {}),
                    "embedding_model": model,
                    "vector_dimension": vector_dim,
                    REBUILD_FIELD: {
                        "target": collection,
                        "job": job.id,
                        "run": run.run_id,
                        "ready": False,
                    },
                },
            )
            self._building[run.run_id] = (writer, collection)
            writer.recreate_collection(staging, vector_dim, hybrid=job.target.hybrid)
            self._state.park_documents(collection)
        return StagedWriter(writer, collection, staging)

    def abandon(self, run_id: str) -> None:
        """Give up the rebuild of a run that ended before the switch, if it had one."""
        building = self._building.pop(run_id, None)
        if building is None:
            return
        writer, collection = building
        try:
            with self._lock(collection):
                self._discard(writer, collection)
        except Exception:
            # The next run on the collection, or the next start, removes it.
            log.warning("removing the rebuild of '%s' failed", collection, exc_info=True)

    def _discard(self, writer: QdrantWriter, collection: str) -> None:
        staging = staging_collection(collection)
        self._state.unpark_documents(collection, staging)
        writer.delete_collection(staging)
        writer.delete_meta_record(staging)

    # ── switching ────────────────────────────────────────────────────────────

    def switch(self, writer: QdrantWriter, job: JobConfig, run: RunRow) -> None:
        """Replace the searched collection by the finished one."""
        collection = job.target.collection
        staging = staging_collection(collection)
        with self._lock(collection):
            record = writer.read_meta(staging)
            if record is None:
                raise RuntimeError(f"the rebuild of '{collection}' has lost its record")
            details = {**_details(record), "ready": True}
            writer.write_meta_record(staging, {**record, REBUILD_FIELD: details})
            # From here on it is finished, not given up.
            self._building.pop(run.run_id, None)
            started = time.monotonic()
            copied = self._finish(writer, {**record, REBUILD_FIELD: details}, job)
        self._state.add_event(
            run.run_id,
            "info",
            f"switched '{collection}' to the rebuilt points: {copied} copied in "
            f"{time.monotonic() - started:.1f} s; until then the previous ones were searched",
        )

    def _finish(
        self, writer: QdrantWriter, record: Mapping[str, object], job: JobConfig | None
    ) -> int:
        details = _details(record)
        collection = str(details["target"])
        staging = staging_collection(collection)
        copied = 0
        # Staging goes last, so without it the points were already copied.
        if staging in writer.collection_names():
            writer.recreate_collection(
                collection,
                writer.collection_dimension(staging),
                hybrid=writer.has_sparse_vector(staging),
            )
            writer.copy_indexes(staging, collection)
            writer.upsert_meta(
                collection,
                str(record["embedding_model"]),
                writer.collection_dimension(staging),
            )
            copied = self._copy(writer, staging, collection)
        self._state.adopt_documents(collection, staging)
        if job is not None:
            self._changes_of().reconcile(job, str(details["run"]))
        writer.delete_collection(staging)
        writer.delete_meta_record(staging)
        return copied

    def _copy(self, writer: QdrantWriter, staging: str, collection: str) -> int:
        """Copy every point but those of documents blocked since they were embedded."""
        blocked: dict[str, set[str]] = {}
        sources: dict[str, set[str]] = {}

        def wanted(payload: Mapping[str, Any]) -> bool:
            job_id, source = str(payload.get("ingest_job")), str(payload.get("source"))
            if job_id not in blocked:
                blocked[job_id] = self._state.blocked_sources(job_id)
            if is_covered(source, blocked[job_id]):
                return False
            sources.setdefault(job_id, set()).add(source)
            return True

        copied = writer.copy_points(staging, collection, wanted)
        # A block set during the copy found some of its points not there yet.
        for job_id, known in blocked.items():
            late = self._state.blocked_sources(job_id) - known
            for source in sorted(sources.get(job_id, set())):
                if late and is_covered(source, late):
                    writer.delete_by_source(collection, job_id, source)
        return copied

    # ── recovery ─────────────────────────────────────────────────────────────

    def settle(self, writer: QdrantWriter, collection: str, job: JobConfig | None) -> None:
        """Bring a rebuild an earlier process did not finish to its end.

        Every run calls it before it writes. A run holds the collection lock, so no
        other run is rebuilding the collection now.
        """
        with self._lock(collection):
            record = writer.read_meta(staging_collection(collection))
            if record is None:
                return
            details = _details(record)
            if not details.get("ready"):
                log.info("removing the unfinished rebuild of '%s'", collection)
                self._discard(writer, collection)
                return
            log.info("finishing the switch of '%s' to its rebuilt points", collection)
            owner = job if job is not None and job.id == details.get("job") else None
            self._finish(writer, record, owner)

    def settle_all(self, writer: QdrantWriter, job_of: JobOf) -> None:
        """``settle`` for every rebuild of a Qdrant that no running run owns."""
        for record in writer.meta_records():
            details = _details(record)
            if "target" not in details:
                continue
            collection = str(details["target"])
            with self._lock(collection):
                # Read again: a run may have removed that rebuild and begun its
                # own since the records were listed.
                current = writer.read_meta(staging_collection(collection))
                if current is None:
                    continue
                details = _details(current)
                owner = self._state.get_run(str(details.get("run")))
                if owner is not None and owner.status == "running":
                    continue
                self.settle(writer, collection, job_of(str(details.get("job"))))


def _details(record: Mapping[str, object]) -> dict[str, Any]:
    details = record.get(REBUILD_FIELD)
    return dict(details) if isinstance(details, dict) else {}
