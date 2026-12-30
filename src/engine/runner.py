"""One ingestion run, end to end.

Invariants this module enforces:

- A document's state row is committed only after all of its chunks are
  upserted successfully; any earlier exit leaves the previous row intact, so
  the next run retries the document.
- Destructive phases (the generation sweep, the vanished-source deletion)
  run only after a clean scan — a failed or interrupted run never deletes.
- The sync step is part of the run's causal chain: a failed sync aborts the
  run before the scan phase ever sees a half-synchronised tree.
"""

import functools
import logging
import math
import os
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from qdrant_client.models import PointStruct

from catalog.connect import CORRELATION_ID, RegistryError
from catalog.schema import ACCESS_FIELDS, FiltersConfig, JobConfig, LocalSource
from chunk import chunk_paragraphs
from chunk.cap import cap_chunks, halve
from chunk.pages import page_ranges
from chunk.sections import section_paths
from config import Settings
from embed.client import (
    EmbedderProtocol,
    EmbeddingInputTooLongError,
    EmbeddingUnavailableError,
)
from embed.data_class import DATA_CLASS_FIELD, FAIL_CLOSED_DATA_CLASS, resolve_data_class
from engine.changes import ChangeRecorder
from engine.guards import check_vanished_deletion
from engine.modes import (
    access_sha,
    archive_params,
    job_params_sha,
    sha256_file,
    sha256_text,
    with_option_params,
)
from engine.options import option_payloads
from engine.progress import DEFAULT_INTERVAL, ProgressFlusher
from engine.rebuild import Rebuilds, is_covered
from extract import (
    DoclingClient,
    DoclingError,
    ProcessedFile,
    TikaClient,
    TikaError,
    process_file,
)
from extract.archive import (
    ARCHIVE_MEDIA_TYPE,
    ArchiveError,
    ArchiveLimits,
    ArchiveMember,
    is_archive,
    read_members,
)
from extract.quality import Quality
from extract.quality import assess as assess_quality
from extract.tables import apply_table_options, is_table_file
from rights import DerivedRights, RightsError, derive_job_rights
from sources import ScannedFile, scan_tree, sync_job
from sources.filters import path_matches
from sources.native import NativeItems, is_native, load_items
from sources.rclone import SyncResult
from state import DocumentRow, RunRow, StateStore, now_iso
from state.models import RunTrigger
from store import QdrantWriter, point_id, point_vector
from store.indexes import option_index_fields

log = logging.getLogger("engine")

Mode = Literal["full", "append", "upsert"]
FullScope = Literal["job", "collection"]

SyncFn = Callable[[JobConfig, Settings], SyncResult]
# Derives a job's rights from its source system; given the scanned paths.
RightsFn = Callable[[JobConfig, Sequence[str]], DerivedRights]

# How often a chunk the embeddings endpoint rejects as too long is halved before
# the document is given up: 6 halvings leave 1/64 of the chunk.
_MAX_SPLIT_DEPTH = 6


class _ChunkTooLongError(Exception):
    """A chunk stayed too long for the model after every split."""
ShouldAbort = Callable[[], bool]


class JobRunner:
    """Executes single runs. Locking and scheduling live one layer above."""

    def __init__(
        self,
        settings: Settings,
        state: StateStore,
        writer_factory: Callable[[str], QdrantWriter],
        tika: TikaClient,
        embedder_factory: Callable[[str, str], EmbedderProtocol],
        sync_fn: SyncFn | None = None,
        progress_interval: float = DEFAULT_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        rights_fn: RightsFn | None = None,
        docling: DoclingClient | None = None,
    ) -> None:
        self._progress_interval = progress_interval
        self._clock = clock
        self._settings = settings
        self._state = state
        # Resolved per run from the job's target connection -- see _execute.
        self._writer_factory = writer_factory
        self._tika = tika
        self._docling = docling
        self._embedder_factory = embedder_factory
        self._sync: SyncFn = sync_fn if sync_fn is not None else sync_job
        # Documents whose access fields a run rewrote without re-embedding,
        # per run id; reported as one event when the scan ends.
        self._access_updates: dict[str, int] = {}
        self._rights: RightsFn = rights_fn or functools.partial(
            derive_job_rights, environ=os.environ
        )
        # Rights a provider derived for a running run, per run id.
        self._run_rights: dict[str, DerivedRights] = {}
        # The data class of the target collection, per run id; read once when
        # the run starts embedding and sent with every embedding request.
        self._data_classes: dict[str, str] = {}
        # Documents a run left waiting for review, per run id; reported likewise.
        self._pending: dict[str, int] = {}
        # Off unless QI_EVENTS_TARGET_URL is set; then every change is recorded.
        self.changes = ChangeRecorder(settings, state)
        self.rebuilds = Rebuilds(state, lambda: self.changes)
        # Where a run that rebuilds its collection writes to, per run id.
        self._staging: dict[str, str] = {}
        # Per-document fields of a native source (sources.native), per run id.
        self._run_items: dict[str, NativeItems] = {}

    # ── public entry ─────────────────────────────────────────────────────────

    def run_job(
        self,
        job: JobConfig,
        trigger: RunTrigger,
        *,
        run_id: str | None = None,
        mode: Mode | None = None,
        full_scope: FullScope | None = None,
        force: bool = False,
        dry_run: bool = False,
        skip_sync: bool = False,
        delete_vanished: bool = True,
        should_abort: ShouldAbort | None = None,
        sibling_job_ids: Sequence[str] = (),
    ) -> RunRow:
        effective_mode: Mode = mode or job.mode
        effective_scope: FullScope = full_scope or job.full_scope
        run = RunRow(
            run_id=run_id or str(uuid.uuid4()),
            job_id=job.id,
            mode=effective_mode,
            full_scope=effective_scope if effective_mode == "full" else None,
            trigger=trigger,
            started_at=now_iso(),
            status="running",
            dry_run=dry_run,
            # What the run does first, so the row is truthful from the moment it exists.
            phase="scanning" if skip_sync or isinstance(job.source, LocalSource) else "syncing",
        )
        self._state.create_run(run)
        # Reads from the connection registry carry the run id into its audit.
        correlation = CORRELATION_ID.set(run.run_id)
        try:
            self._execute(
                job,
                run,
                effective_mode,
                effective_scope,
                force=force,
                dry_run=dry_run,
                skip_sync=skip_sync,
                delete_vanished=delete_vanished,
                should_abort=should_abort or (lambda: False),
                sibling_job_ids=sibling_job_ids,
            )
        except EmbeddingUnavailableError as exc:
            run.status = "failed"
            run.error = str(exc)
            self._state.add_event(run.run_id, "error", str(exc), source="embed")
        except RegistryError as exc:
            run.status = "failed"
            run.error = f"connection registry: {exc}"
            self._state.add_event(run.run_id, "error", run.error, source="sync")
        except RightsError as exc:
            run.status = "failed"
            run.error = f"rights: {exc}"
            self._state.add_event(run.run_id, "error", run.error)
        except Exception as exc:
            log.exception("[%s] run %s crashed", job.id, run.run_id)
            run.status = "failed"
            run.error = f"{type(exc).__name__}: {exc}"
            self._state.add_event(run.run_id, "error", run.error)
        finally:
            CORRELATION_ID.reset(correlation)
            self._run_rights.pop(run.run_id, None)
            self._run_items.pop(run.run_id, None)
            self._staging.pop(run.run_id, None)
            # Only a rebuild the run did not switch to: what was searched stays.
            self.rebuilds.abandon(run.run_id)

        self._data_classes.pop(run.run_id, None)
        if run.status == "running":
            run.status = "success"
        if self._docling is not None and job.extraction.engine == "docling":
            # Results of tasks this run gave up on would otherwise stay in
            # docling-serve's memory; anything older than one document's
            # timeout no longer belongs to a conversion in flight.
            self._docling.clear_stale_results(self._settings.docling_timeout + 60.0)
        run.finished_at = now_iso()
        run.phase = None
        run.current = None
        self._state.update_run(run)
        self._state.prune_runs(job.id, self._settings.run_history_limit)
        self.changes.forget(run.run_id)
        return run

    # ── run phases ───────────────────────────────────────────────────────────

    def _execute(
        self,
        job: JobConfig,
        run: RunRow,
        mode: Mode,
        scope: FullScope,
        *,
        force: bool,
        dry_run: bool,
        skip_sync: bool,
        delete_vanished: bool,
        should_abort: ShouldAbort,
        sibling_job_ids: Sequence[str],
    ) -> None:
        settings = self._settings
        collection = job.target.collection
        # One connection per collection is enforced at load time, so the whole
        # run writes through this one writer.
        writer = self._writer_factory(job.target.connection)
        progress = ProgressFlusher(
            self._state, run, interval=self._progress_interval, clock=self._clock
        )

        if mode == "full" and scope == "collection" and sibling_job_ids and not force:
            run.status = "failed"
            run.error = (
                f"full_scope: collection would drop data of jobs "
                f"{', '.join(sorted(sibling_job_ids))} serving '{collection}'; "
                "re-run with force to override"
            )
            self._state.add_event(run.run_id, "error", run.error)
            return

        # Phase 1: sync — inside the causal chain of this run.
        if skip_sync or isinstance(job.source, LocalSource):
            run.sync_status = "skipped"
        else:
            sync_result = self._sync(job, settings)
            run.sync_status = "ok" if sync_result.ok else "failed"
            if sync_result.stderr_tail:
                run.sync_stderr_tail = sync_result.stderr_tail
            if not sync_result.ok:
                run.status = "failed"
                run.error = (
                    sync_result.refused.run_error()
                    if sync_result.refused is not None
                    else f"sync failed with exit code {sync_result.returncode}"
                )
                self._state.add_event(run.run_id, "error", run.error, source="sync")
                return
            progress.phase("scanning")

        if is_native(job.source):
            # What the cache cannot carry: current name and path, mail headers and
            # the rights a source derives. Read even when the sync was skipped.
            items = load_items(job, settings)
            self._run_items[run.run_id] = items
            for message in items.warnings:
                log.warning("[%s] rights: %s", job.id, message)
                self._state.add_event(run.run_id, "warning", f"rights: {message}")

        if not dry_run:
            # Before anything is written: a switch that was cut short still replaces
            # the points of the collection.
            self.rebuilds.settle(writer, collection, job)

        # Phase 2: embedding probe and collection preparation.
        assert job.embedding.model is not None  # guaranteed by the loader
        model = job.embedding.model
        # The class comes from the collection alone, and is known before the
        # first request: the dimension probe is an embedding request too.
        data_class = self._data_class(writer, job, run, collection)
        self._data_classes[run.run_id] = data_class
        embedder = self._embedder_factory(model, data_class)
        vector_dim = embedder.probe_dimension()
        run.embed_calls += 1
        if job.review != "off" and not dry_run:
            # Before a full run forgets the state: what was searchable when review
            # was switched on stays searchable.
            self._state.approve_indexed(job.id)
        if not dry_run:
            self.changes.begin(job, run.run_id, full=mode == "full")

        live = writer
        rebuilds = False
        whole = mode == "full" and scope == "collection"
        if not dry_run:
            rebuilds = whole and self.rebuilds.needed(
                writer, collection, vector_dim, model, hybrid=job.target.hybrid
            )
            if rebuilds:
                # The supported way to change a collection's model/dimension: built
                # next to the searched one, which stays until the switch.
                self.changes.hold(run.run_id)
                staged = self.rebuilds.begin(writer, job, run, model, vector_dim)
                self._staging[run.run_id] = staged.staging
                writer = staged
            else:
                # Forget the state so every document re-extracts and re-embeds. Points
                # are overwritten in place, and the sweep removes the rest. A whole
                # collection is forgotten further down, once its rights are current.
                if mode == "full" and not whole:
                    self._state.delete_documents_for_job(job.id)
                writer.ensure_collection(collection, vector_dim, model, hybrid=job.target.hybrid)
                if whole:
                    writer.ensure_text_index(collection)

        # Phase 3: scan.
        scan_root = (
            Path(job.source.path)
            if isinstance(job.source, LocalSource)
            else Path(settings.cache_dir) / job.source.label
        )
        # A native source applies the filters to the real paths while it syncs;
        # its cache holds documents by id, which the patterns would not match.
        files = scan_tree(scan_root, FiltersConfig() if is_native(job.source) else job.filters)
        run.files_seen = len(files)
        if files and delete_vanished:  # a batch caller feeds only part of the tree
            self._warn_unused_rules(job, run, files)
        if job.rights_provider is not None:
            # Before any document is written: a provider that fails fails the run,
            # it never falls back to rights the job did not derive.
            self._derive_rights(job, run, files, dry_run=dry_run)
        if rebuilds:
            self._reconcile_searched(
                live, job, run, files, self._state.parked_documents(job.id)
            )
        elif whole and not dry_run:
            self._reconcile_searched(
                live, job, run, files, self._state.list_documents(job.id)
            )
            self._state.delete_documents_for_collection(collection)
        progress.phase("embedding")

        if not dry_run:
            writer.ensure_field_indexes(collection, option_index_fields(job))
            if job.target.text_index:
                writer.ensure_text_index(collection)
        base_sha = job_params_sha(job, settings)
        # chunking.table changes the chunks of tables only: other files keep their hash.
        params_sha = with_option_params(base_sha, job, tables=False)
        table_params_sha = with_option_params(base_sha, job)
        archive_params_sha = archive_params(params_sha, job, settings)
        max_bytes = job.filters.max_file_bytes or settings.max_file_bytes

        skipped_blocked = 0
        known_sources: set[str] = set()
        if mode == "append":
            known_sources = self._append_known_sources(writer, job, run, collection)
            # A document waiting for review is known but not indexed: append must
            # still index it once it is approved.
            known_sources -= self._state.sources_with_status(job.id, "pending_review")

        seen: set[str] = set()
        for index, file in enumerate(files):
            # Every file counts, the ones skipped as unchanged included: this is what a
            # progress bar divides by files_seen. Set before the abort check so an
            # aborted run keeps the number of files it really got through.
            run.files_done = index
            if should_abort():
                run.status = "interrupted"
                run.error = "interrupted by shutdown"
                self._state.add_event(run.run_id, "warning", run.error)
                return
            progress.tick(file.rel_path)
            source = job.source_uri(file.rel_path)
            seen.add(source)
            if self._state.is_blocked(job.id, source):
                # Asked per file, so a block set while the run works takes effect at
                # once. Counted as seen, so a blocked file is no reason for the guards.
                skipped_blocked += 1
                if not dry_run:
                    self._drop_blocked(writer, job, run, source)
                continue
            name = self._display_name(run, file.rel_path)
            expand = job.expand_archives and is_archive(name)
            # A file approved inside a known archive is only reached by reading it.
            if (
                mode == "append"
                and source in known_sources
                and not (expand and self._member_released(job, source))
            ):
                self._count_append_drift(job, run, file, source)
                continue
            if expand:
                file_params_sha = archive_params_sha
            else:
                file_params_sha = table_params_sha if is_table_file(name) else params_sha
            seen |= self._process_one(
                writer,
                job,
                run,
                file,
                source,
                file_params_sha,
                max_bytes,
                model,
                vector_dim,
                dry_run=dry_run,
                append=mode == "append",
            )

        run.files_done = len(files)
        self._report_curation(run, skipped_blocked, dry_run=dry_run)
        access_updates = self._access_updates.pop(run.run_id, 0)
        if access_updates:
            verb = "would update" if dry_run else "updated"
            self._state.add_event(
                run.run_id,
                "info",
                f"{verb} the access fields of {access_updates} indexed documents "
                "without re-embedding",
            )
        if not dry_run and (mode == "full" or (mode == "upsert" and delete_vanished)):
            progress.phase("cleaning up")

        # Phase 4: destructive phases — only after a clean scan. A caller that
        # feeds documents in batches opts out of the deletion of what is missing.
        if mode == "upsert" and not dry_run and delete_vanished:
            self._delete_vanished(writer, job, run, collection, seen, force)
            if run.status != "running":
                return
        if rebuilds:
            refusal = None if force else self._rebuild_refusal(live, writer, job)
            if refusal:
                run.status = "aborted_guard"
                run.error = f"{refusal}; re-run with force to replace it all the same"
                self._state.add_event(run.run_id, "error", run.error)
                return
            self.rebuilds.switch(live, job, run)
        elif mode == "full" and not dry_run:
            sweep_job = None if scope == "collection" else job.id
            writer.sweep_stale(collection, run.run_id, sweep_job)
            self.changes.swept(job, run.run_id)

        if not dry_run:
            live.upsert_meta(collection, model, vector_dim)

    def _rebuild_refusal(
        self, live: QdrantWriter, staged: QdrantWriter, job: JobConfig
    ) -> str | None:
        """Why a finished rebuild must not replace the searched collection, if so."""
        collection = job.target.collection
        points = live.count_points(collection)
        if not points:
            return None
        # During a rebuild the rows of the job are those of this run.
        failed = self._state.sources_with_status(job.id, "failed_extract")
        failed |= self._state.sources_with_status(job.id, "failed_embed")
        if failed:
            # Asked of the searched collection itself: after a failed update the row of
            # a document no longer tells that its last good version is still searched.
            searched = live.facet_sources(collection, job.id, limit=points)
            indexed = self._state.sources_with_status(job.id, "indexed")
            lost = sorted(each for each in searched - indexed if is_covered(each, failed))
            if lost:
                named = ", ".join(lost[:3]) + (", …" if len(lost) > 3 else "")
                return (
                    f"{len(lost)} of the documents searched in '{collection}' failed in the "
                    f"rebuild ({named}), so the collection stays as it is"
                )
        if not staged.count_points(collection):
            return (
                f"the rebuild of '{collection}' holds no points, so the collection stays as it is"
            )
        return None

    def _derive_rights(
        self, job: JobConfig, run: RunRow, files: Sequence[ScannedFile], *, dry_run: bool
    ) -> None:
        rights = self._rights(job, [file.rel_path for file in files])
        for message in rights.warnings:
            log.warning("[%s] rights: %s", job.id, message)
            self._state.add_event(run.run_id, "warning", f"rights: {message}")
        self._run_rights[run.run_id] = rights
        if not dry_run:
            self._state.save_job_rights(job.id, run.run_id, rights.as_dict())

    def _reconcile_searched(
        self,
        live: QdrantWriter,
        job: JobConfig,
        run: RunRow,
        files: Sequence[ScannedFile],
        rows: Sequence[DocumentRow],
    ) -> None:
        """Bring the rights of the points searched during a rebuild up to date.

        They stay searchable for as long as the rebuild takes, so a right withdrawn
        before it must not hold until the switch, or until the run has reached the
        document. ``rows`` describe these points: the parked ones, or those of the
        state before a rebuild in place forgets them.
        """
        paths = {job.source_uri(file.rel_path): file.rel_path for file in files}
        stale: dict[str, tuple[str | None, list[str]]] = {}
        for row in rows:
            # An embedded document has the rights of the file it is in; the name of
            # that file may contain the separator itself.
            owner = row.source
            while owner not in paths and "!" in owner:
                owner = owner.rsplit("!", 1)[0]
            if owner not in paths:
                continue
            sha = access_sha(self._access_payload(job, run, paths[owner]))
            if row.rights_sha != sha:
                stale.setdefault(paths[owner], (sha, []))[1].append(row.source)
        managed = (*ACCESS_FIELDS, *getattr(job.source, "item_fields", ()))
        for rel_path, (sha, sources) in stale.items():
            access = self._access_payload(job, run, rel_path)
            live.set_access(job.target.collection, job.id, sources, access, managed)
            self._state.set_parked_rights(job.id, sources, sha)
            self._access_updates[run.run_id] = self._access_updates.get(run.run_id, 0) + 1

    def _access_payload(self, job: JobConfig, run: RunRow, rel_path: str) -> dict[str, Any]:
        """The fields of a file that change without re-embedding.

        The access fields, derived for this run by a rights provider or taken
        from the catalog, overlaid for a native source with the fields it keeps
        per document (current name and path, mail headers, derived rights). They
        share one hash, so a renamed file or a changed permission is rewritten in
        place.
        """
        rights = self._run_rights.get(run.run_id)
        access: dict[str, Any] = dict(
            rights.access_payload(job.target.acl_tags, rel_path)
            if rights is not None
            else job.target.access_payload(rel_path)
        )
        items = self._run_items.get(run.run_id)
        if items is not None:
            access.update(items.overlay(rel_path))
        return access

    def _display_name(self, run: RunRow, rel_path: str) -> str:
        """The name extraction sees: a native source's real file name, if it has one."""
        items = self._run_items.get(run.run_id)
        name = items.fields.get(rel_path, {}).get("item_name") if items is not None else None
        return name if isinstance(name, str) and name else rel_path

    def _data_class(
        self, writer: QdrantWriter, job: JobConfig, run: RunRow, collection: str
    ) -> str:
        """The data class of the target collection, logged once per run."""
        meta = writer.read_meta(collection)
        data_class = resolve_data_class(meta)
        if data_class == FAIL_CLOSED_DATA_CLASS and meta is not None:
            raw = meta.get(DATA_CLASS_FIELD)
            if raw != FAIL_CLOSED_DATA_CLASS:
                message = (
                    f"collection '{collection}' declares the unknown data class "
                    f"{raw!r}; embedding as '{FAIL_CLOSED_DATA_CLASS}'"
                )
                log.warning("[%s] %s", job.id, message)
                self._state.add_event(run.run_id, "warning", message)
        log.info(
            "[%s] run %s embeds for collection '%s' with data class '%s'",
            job.id,
            run.run_id,
            collection,
            data_class,
        )
        return data_class

    def _waits_for_review(
        self, job: JobConfig, state_row: DocumentRow | None, source: str, quality: Quality
    ) -> bool:
        """Whether a document must wait for approval instead of being indexed.

        Only a document that was never indexed waits: a new version of an indexed
        one replaces it as before. ``approve_indexed`` approves the indexed ones at
        the start of the run, so a full run that forgot them does not hold them back.
        """
        if job.review == "off" or (job.review == "flagged" and not quality.flags):
            return False
        if state_row is not None and state_row.status == "indexed":
            return False
        return not self._state.is_approved(job.id, source)

    def _released(self, job: JobConfig, source: str) -> bool:
        """Whether a document waiting for review may now be indexed: it was approved,
        or the job no longer holds such a document back."""
        if job.review == "off" or self._state.is_approved(job.id, source):
            return True
        if job.review == "flagged":
            return source not in self._state.quality_of(job.id, [source])
        return False

    def _drop_blocked(
        self, writer: QdrantWriter, job: JobConfig, run: RunRow, source: str
    ) -> None:
        """Remove what a run indexed of a document while it was being blocked.

        Blocking deletes the points at once, but a run that was embedding the file
        at that moment writes them again; without this they would stay for good.
        """
        if self._state.get_document(job.id, source) is None:
            return
        tracked = sorted(
            each
            for each in self._state.list_sources(job.id)
            if each == source or each.startswith(source + "!")
        )
        for each in tracked:
            writer.delete_by_source(job.target.collection, job.id, each)
            self._state.delete_document(job.id, each)
            self.changes.removed(job, run.run_id, each)

    def _report_curation(self, run: RunRow, skipped_blocked: int, *, dry_run: bool) -> None:
        pending = self._pending.pop(run.run_id, 0)
        if pending:
            verb = "would wait" if dry_run else "wait"
            self._state.add_event(
                run.run_id, "info", f"{pending} new documents {verb} for review"
            )
        if skipped_blocked:
            self._state.add_event(
                run.run_id, "info", f"skipped {skipped_blocked} blocked documents"
            )

    def _warn_unused_rules(
        self, job: JobConfig, run: RunRow, files: Sequence[ScannedFile]
    ) -> None:
        """Report access rules that no scanned file falls under.

        A misspelt prefix leaves its folder with the job-wide rights, which are
        usually the wider ones, so it must not go unnoticed.
        """
        for rule in job.target.acl_rules:
            if not any(rule.matches(file.rel_path) for file in files):
                self._state.add_event(
                    run.run_id,
                    "warning",
                    f"acl_rules: no scanned file lies below '{rule.prefix}', so the rule "
                    "has no effect; prefixes are compared exactly, upper and lower case "
                    "included",
                )

    def _append_known_sources(
        self, writer: QdrantWriter, job: JobConfig, run: RunRow, collection: str
    ) -> set[str]:
        state_sources = self._state.list_sources(job.id)
        probe = job.append_probe
        if probe == "state":
            return state_sources
        if probe == "qdrant":
            return self._facet_sources_if_possible(writer, collection, job.id)
        # auto: state, unless the state is empty while the collection is not —
        # that combination means the state volume was lost, and appending
        # everything again would duplicate the corpus.
        if not state_sources and self._collection_has_job_points(writer, collection, job.id):
            message = (
                "state is empty but the collection already holds points for this "
                "job; reconstructing the known-source set from the source facet"
            )
            log.warning("[%s] %s", job.id, message)
            self._state.add_event(run.run_id, "warning", message)
            return self._facet_sources_if_possible(writer, collection, job.id)
        return state_sources

    def _collection_has_job_points(
        self, writer: QdrantWriter, collection: str, job_id: str
    ) -> bool:
        if collection not in writer.collection_names():
            return False
        return writer.count_points(collection, job_id) > 0

    def _facet_sources_if_possible(
        self, writer: QdrantWriter, collection: str, job_id: str
    ) -> set[str]:
        if collection not in writer.collection_names():
            return set()
        return writer.facet_sources(collection, job_id)

    def _count_append_drift(
        self, job: JobConfig, run: RunRow, file: ScannedFile, source: str
    ) -> None:
        """append never updates; make silent drift from the source visible."""
        existing = self._state.get_document(job.id, source)
        if existing is not None and (
            existing.size != file.size or existing.mtime_ns != file.mtime_ns
        ):
            run.docs_skipped_changed += 1
        else:
            run.docs_unchanged += 1

    # ── per-file pipeline ────────────────────────────────────────────────────

    def _process_one(
        self,
        writer: QdrantWriter,
        job: JobConfig,
        run: RunRow,
        file: ScannedFile,
        source: str,
        params_sha: str,
        max_bytes: int,
        model: str,
        vector_dim: int,
        *,
        dry_run: bool,
        append: bool,
    ) -> set[str]:
        """Returns every source this file accounts for (itself + embedded)."""
        if not dry_run:
            # A file inside this one, blocked while a run was embedding it.
            prefix = source + "!"
            for each in sorted(self._state.blocked_sources(job.id)):
                if each.startswith(prefix):
                    self._drop_blocked(writer, job, run, each)
        state_row = self._state.get_document(job.id, source)
        # First, whatever becomes of the file below: a version that fails to
        # extract or embed, or is skipped now, leaves the points of the last good
        # version searchable, and those must not keep rights that were withdrawn.
        if state_row is not None:
            self._reconcile_access(writer, job, run, state_row, file, source, dry_run=dry_run)
        elif is_archive(self._display_name(run, file.rel_path)):
            # A first read that broke off leaves files of the archive indexed
            # while the archive has no row to reach them through.
            for each in sorted(self._embedded_sources_in_state(job, source)):
                row = self._state.get_document(job.id, each)
                if row is not None:
                    self._reconcile_access(writer, job, run, row, file, each, dry_run=dry_run)
        written_rights = state_row.rights_sha if state_row is not None else None

        if file.size > max_bytes:
            if not dry_run:
                self._save_row(
                    job,
                    run,
                    file,
                    source,
                    "skipped_too_large",
                    params_sha,
                    content_sha="-",
                    rights_sha=written_rights,
                )
            return {source}

        # Released while it waited for review: index it, even though the file is unchanged.
        name = self._display_name(run, file.rel_path)
        expand = job.expand_archives and is_archive(name)
        released = (
            state_row is not None
            and state_row.status == "pending_review"
            and self._released(job, source)
        ) or (expand and state_row is not None and self._member_released(job, source))

        # Stage 1: same stat and same params — untouched, zero I/O.
        if (
            not released
            and state_row is not None
            and state_row.params_sha == params_sha
            and state_row.size == file.size
            and state_row.mtime_ns == file.mtime_ns
        ):
            run.docs_unchanged += 1
            return {source} | self._embedded_sources_in_state(job, source)

        content_sha = sha256_file(file.abs_path)
        run.bytes_read += file.size

        # Stage 2: touch-only change — advance the stat, do not re-embed.
        if (
            not released
            and state_row is not None
            and state_row.params_sha == params_sha
            and state_row.content_sha == content_sha
        ):
            if not dry_run:
                state_row.size = file.size
                state_row.mtime_ns = file.mtime_ns
                self._state.upsert_document(state_row)
            run.docs_unchanged += 1
            return {source} | self._embedded_sources_in_state(job, source)

        if expand:
            return self._process_archive(
                writer, job, run, file, source, params_sha, content_sha, state_row,
                max_bytes, model, dry_run=dry_run, append=append,
            )  # fmt: skip
        if is_archive(name) and not dry_run:
            # expand_archives was switched off: its documents go with it.
            for member in sorted(self._embedded_sources_in_state(job, source)):
                self._forget_document(writer, job, run, member)
        return self._process_content(
            writer, job, run, file, source, file.rel_path, name, params_sha, content_sha,
            state_row, model, dry_run=dry_run,
        )  # fmt: skip

    def _process_content(
        self,
        writer: QdrantWriter,
        job: JobConfig,
        run: RunRow,
        file: ScannedFile,
        source: str,
        rel_path: str,
        name: str,
        params_sha: str,
        content_sha: str,
        state_row: DocumentRow | None,
        model: str,
        *,
        dry_run: bool,
        in_archive: bool = False,
    ) -> set[str]:
        """Extract, check and index one document whose content changed.

        ``file`` is a scanned file or a member of an archive; for a member its
        ``rel_path`` is the archive's, which decides the rights, and ``rel_path``
        names the member itself.
        """
        written_rights = state_row.rights_sha if state_row is not None else None
        try:
            processed = process_file(
                file.abs_path,
                name,
                job.chunking,
                self._settings,
                self._tika,
                extraction=job.extraction,
                docling=self._docling,
            )
            processed = apply_table_options(processed, name, job.chunking)
        except (TikaError, DoclingError) as exc:
            run.docs_failed += 1
            if not dry_run:
                self._save_row(
                    job,
                    run,
                    file,
                    source,
                    "failed_extract",
                    params_sha,
                    content_sha=content_sha,
                    last_error=str(exc),
                    rel_path=rel_path,
                    rights_sha=written_rights,
                )
            self._state.add_event(
                run.run_id, "error", f"extraction failed: {exc}", source=source
            )
            return {source}

        for note in processed.notes:
            self._state.add_event(run.run_id, "warning", note, source=source)

        quality = assess_quality(processed)
        if not dry_run:
            self._state.set_quality(job.id, source, quality.flags, quality.detail, run.run_id)

        if processed.status == "unsupported":
            if not dry_run:
                self._save_row(
                    job,
                    run,
                    file,
                    source,
                    "skipped_unsupported",
                    params_sha,
                    content_sha=content_sha,
                    media_type=processed.media_type,
                    rel_path=rel_path,
                    rights_sha=written_rights,
                    extraction=processed.extraction,
                )
            return {source}

        if processed.status == "no_text":
            # Logged once; the state row keeps it from being retried until the
            # file itself changes.
            if state_row is None or state_row.status != "skipped_no_text":
                self._state.add_event(
                    run.run_id,
                    "info",
                    "no extractable text (scanned or empty document)",
                    source=source,
                )
            if not dry_run:
                self._save_row(
                    job,
                    run,
                    file,
                    source,
                    "skipped_no_text",
                    params_sha,
                    content_sha=content_sha,
                    media_type=processed.media_type,
                    rel_path=rel_path,
                    rights_sha=written_rights,
                    extraction=processed.extraction,
                )
            return {source}

        text_sha = sha256_text(processed.text)

        # Stage 3: binary changed, text identical — advance hashes, no re-embed.
        if (
            state_row is not None
            and state_row.params_sha == params_sha
            and state_row.text_sha == text_sha
            and state_row.status == "indexed"
        ):
            if not dry_run:
                state_row.size = file.size
                state_row.mtime_ns = file.mtime_ns
                state_row.content_sha = content_sha
                self._state.upsert_document(state_row)
            run.docs_unchanged += 1
            return {source} | self._embedded_sources_in_state(job, source)

        # An archive was released as a whole; of its members only flagged ones wait.
        reviewed = not in_archive or job.review == "flagged"
        if reviewed and self._waits_for_review(job, state_row, source, quality):
            self._pending[run.run_id] = self._pending.get(run.run_id, 0) + 1
            if not dry_run:
                self._save_row(
                    job,
                    run,
                    file,
                    source,
                    "pending_review",
                    params_sha,
                    content_sha=content_sha,
                    text_sha=text_sha,
                    media_type=processed.media_type,
                    rel_path=rel_path,
                    rights_sha=written_rights,
                )
            return {source}

        if dry_run:
            run.docs_indexed += 1
            self._state.add_event(
                run.run_id,
                "info",
                f"dry run: would index {len(processed.chunks)} chunks",
                source=source,
            )
            return {source}

        produced = {source}
        indexed = self._index_document(
            writer,
            job,
            run,
            file,
            source,
            rel_path,
            processed.chunks,
            processed,
            params_sha,
            content_sha,
            text_sha,
            model,
        )
        if indexed and job.expand_embedded and processed.embedded:
            produced |= self._index_embedded(
                writer, job, run, file, source, rel_path, processed, params_sha, content_sha,
                model,
            )
        return produced

    # ── archives ─────────────────────────────────────────────────────────────

    def _member_released(self, job: JobConfig, source: str) -> bool:
        """Whether a member of an archive waited for review and may be indexed now."""
        prefix = source + "!"
        return any(
            member.startswith(prefix) and self._released(job, member)
            for member in self._state.sources_with_status(job.id, "pending_review")
        )

    def _process_archive(
        self,
        writer: QdrantWriter,
        job: JobConfig,
        run: RunRow,
        file: ScannedFile,
        source: str,
        params_sha: str,
        content_sha: str,
        state_row: DocumentRow | None,
        max_bytes: int,
        model: str,
        *,
        dry_run: bool,
        append: bool,
    ) -> set[str]:
        """Every file of an archive becomes its own document under ``archive!path``.

        The archive's own row is written last, so a run that stops halfway reads
        the archive again; members that did not change are not embedded again.
        An ``append`` run adds files only: it updates and removes none.
        """
        known = self._embedded_sources_in_state(job, source)
        rights = state_row.rights_sha if state_row is not None else None

        if self._waits_for_review(job, state_row, source, Quality(flags=[])):
            self._pending[run.run_id] = self._pending.get(run.run_id, 0) + 1
            if not dry_run:
                self._save_row(
                    job, run, file, source, "pending_review", params_sha,
                    content_sha=content_sha, media_type=ARCHIVE_MEDIA_TYPE, rights_sha=rights,
                )  # fmt: skip
            return {source} | known

        settings = self._settings
        limits = ArchiveLimits(
            max_entries=settings.archive_max_entries,
            max_total_bytes=settings.archive_max_bytes,
            max_ratio=settings.archive_max_ratio,
            max_member_bytes=max_bytes,
        )
        # Below the cache, which is sized for documents. A label never starts with
        # a dot, so no job scans it; one run per job uses the folder at a time.
        workdir = Path(settings.cache_dir) / ".archives" / job.id
        blocked = self._state.blocked_sources(job.id)
        base_sha = job_params_sha(job, settings)
        shown = self._display_name(run, file.rel_path)
        current: set[str] = set()
        try:
            for member in read_members(file.abs_path, workdir, limits):
                # Excludes apply inside an archive as well. Includes do not: the
                # archive itself was included, its members have other names.
                if not path_matches(
                    FiltersConfig(exclude=job.filters.exclude), f"{shown}/{member.name}"
                ):
                    continue
                member_source = f"{source}!{member.name}"
                current.add(member_source)
                current |= {each for each in known if each.startswith(member_source + "!")}
                if member.path is None:
                    self._state.add_event(
                        run.run_id,
                        "warning",
                        f"left out of the archive: {member.reason}",
                        source=member_source,
                    )
                    continue
                if member_source in blocked:
                    continue
                current |= self._process_member(
                    writer, job, run, file, member_source, member, base_sha, model,
                    dry_run=dry_run, append=append,
                )  # fmt: skip
        except ArchiveError as exc:
            run.docs_failed += 1
            if not dry_run:
                self._save_row(
                    job, run, file, source, "failed_extract", params_sha,
                    content_sha=content_sha, media_type=ARCHIVE_MEDIA_TYPE,
                    last_error=str(exc), rights_sha=rights,
                )  # fmt: skip
            self._state.add_event(run.run_id, "error", str(exc), source=source)
            return {source} | known | current

        if append:
            current |= known
        if not dry_run:
            for gone in sorted(known - current):
                self._forget_document(writer, job, run, gone)
            # After an append run over a changed archive the row keeps the old
            # state, so that the next upsert run still sees the change.
            outdated = (
                append
                and state_row is not None
                and state_row.status == "indexed"
                and state_row.content_sha != content_sha
            )
            if not outdated:
                self._save_row(
                    job, run, file, source, "indexed", params_sha,
                    content_sha=content_sha, media_type=ARCHIVE_MEDIA_TYPE,
                    rights_sha=access_sha(self._access_payload(job, run, file.rel_path)),
                )  # fmt: skip
        return {source} | current

    def _forget_document(
        self, writer: QdrantWriter, job: JobConfig, run: RunRow, source: str
    ) -> None:
        """Take one document out of the index and the state."""
        writer.delete_by_source(job.target.collection, job.id, source)
        self._state.delete_document(job.id, source)
        run.docs_deleted += 1
        self.changes.removed(job, run.run_id, source)

    def _process_member(
        self,
        writer: QdrantWriter,
        job: JobConfig,
        run: RunRow,
        file: ScannedFile,
        source: str,
        member: ArchiveMember,
        base_sha: str,
        model: str,
        *,
        dry_run: bool,
        append: bool,
    ) -> set[str]:
        assert member.path is not None
        params_sha = with_option_params(base_sha, job, tables=is_table_file(member.name))
        content_sha = sha256_file(member.path)
        row = self._state.get_document(job.id, source)
        if append and row is not None and row.status == "indexed":
            run.docs_unchanged += 1
            return {source}
        settled = row is not None and (
            row.status == "indexed"
            or row.status.startswith("skipped_")
            or (row.status == "pending_review" and not self._released(job, source))
        )
        if (
            row is not None
            and settled
            and row.params_sha == params_sha
            and row.content_sha == content_sha
        ):
            if row.status == "pending_review":
                self._pending[run.run_id] = self._pending.get(run.run_id, 0) + 1
            else:
                run.docs_unchanged += 1
            return {source}
        content = ScannedFile(
            rel_path=file.rel_path,
            abs_path=member.path,
            size=member.size,
            mtime_ns=file.mtime_ns,
        )
        return self._process_content(
            writer, job, run, content, source, f"{file.rel_path}!{member.name}", member.name,
            params_sha, content_sha, row, model, dry_run=dry_run, in_archive=True,
        )  # fmt: skip

    def _index_document(
        self,
        writer: QdrantWriter,
        job: JobConfig,
        run: RunRow,
        file: ScannedFile,
        source: str,
        rel_path: str,
        chunks: list[str],
        processed: ProcessedFile,
        params_sha: str,
        content_sha: str,
        text_sha: str,
        model: str,
    ) -> bool:
        embedder = self._embedder_factory(model, self._data_classes[run.run_id])
        batch_size = job.embedding.batch_size or self._settings.embed_batch_size
        try:
            # Option fields belong to the chunks as cut; a chunk split on the way
            # hands its fields to each of its pieces.
            by_chunk = option_payloads(job, processed, len(chunks))
            chunks, vectors, origins = self._embed_chunks(embedder, chunks, batch_size, run)
        except _ChunkTooLongError as exc:
            run.docs_failed += 1
            previous = self._state.get_document(job.id, source)
            self._save_row(
                job,
                run,
                file,
                source,
                "failed_embed",
                params_sha,
                content_sha=content_sha,
                text_sha=text_sha,
                media_type=processed.media_type,
                last_error=str(exc),
                rights_sha=previous.rights_sha if previous is not None else None,
                extraction=processed.extraction,
            )
            self._state.add_event(run.run_id, "error", str(exc), source=source)
            return False

        if len(vectors) != len(chunks):
            run.docs_failed += 1
            # The points of the last good version stay, with the rights last
            # written for them.
            previous = self._state.get_document(job.id, source)
            self._save_row(
                job,
                run,
                file,
                source,
                "failed_embed",
                params_sha,
                content_sha=content_sha,
                text_sha=text_sha,
                media_type=processed.media_type,
                last_error=f"{len(chunks)} chunks but {len(vectors)} vectors",
                rights_sha=previous.rights_sha if previous is not None else None,
                extraction=processed.extraction,
            )
            return False

        # Shrinking documents: stale higher-index chunks go away here, inside
        # the same run.
        writer.delete_by_source(job.target.collection, job.id, source)

        file_mtime_iso = datetime.fromtimestamp(file.mtime_ns / 1e9, tz=UTC).isoformat()
        ingested_at = now_iso()
        extras = [by_chunk[origin] for origin in origins]
        # From the scanned file, not rel_path: an embedded document takes the
        # rights of its container.
        access = self._access_payload(job, run, file.rel_path)
        file_name = rel_path.rsplit("/", 1)[-1]
        # Over the chunks that are really written, so a chunk split further on
        # the way still gets its own pages.
        pages = page_ranges(processed.text, processed.page_starts or [], chunks)
        has_headings = processed.format_class == "markdown" or processed.extraction == "docling"
        sections = section_paths(processed.text, chunks) if has_headings else [None] * len(chunks)
        points = []
        for index, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True)):
            payload: dict[str, object] = {
                "text": chunk,
                "source": source,
                "ingest_job": job.id,
                "ingest_run": run.run_id,
                "collection": job.target.collection,
                "title": processed.title,
                "file_name": file_name,
                "rel_path": rel_path,
                "source_label": job.source.label,
                "chunk_index": index,
                "total_chunks": len(chunks),
                "file_type": Path(file_name).suffix.lstrip(".").lower(),
                "media_type": processed.media_type,
                "file_mtime": file_mtime_iso,
                "file_size": file.size,
                "content_sha256": content_sha,
                "ingested_at": ingested_at,
                "embedding_model": model,
                "extraction": processed.extraction,
            }
            page = pages[index]
            if page is not None:
                payload["page_start"], payload["page_end"] = page
            section = sections[index]
            if section is not None:
                payload["section"] = section
            payload.update(access)
            payload.update(extras[index])
            payload.update(job.target.extra_payload)
            points.append(
                PointStruct(
                    id=point_id(job.id, source, index),
                    vector=point_vector(vector, chunk, hybrid=job.target.hybrid),
                    payload=payload,
                )
            )

        writer.upsert_points(job.target.collection, points)
        run.docs_indexed += 1
        run.chunks_upserted += len(points)

        # The state row commits only now — after every chunk is upserted. The change
        # event follows it, so a crash in between loses no committed document.
        self._save_row(
            job,
            run,
            file,
            source,
            "indexed",
            params_sha,
            content_sha=content_sha,
            text_sha=text_sha,
            media_type=processed.media_type,
            chunk_count=len(points),
            rel_path=rel_path,
            rights_sha=access_sha(access),
            extraction=processed.extraction,
        )
        self.changes.indexed(job, run.run_id, source, content_sha)
        return True

    def _embed_chunks(
        self,
        embedder: EmbedderProtocol,
        chunks: list[str],
        batch_size: int,
        run: RunRow,
    ) -> tuple[list[str], list[list[float]], list[int]]:
        """Vectors for ``chunks``; chunks the endpoint rejects as too long are
        halved until they fit. Returns the chunks that were really embedded, their
        vectors, and for each the index of the chunk in ``chunks`` it came from.

        Raises _ChunkTooLongError when a piece is still too long after
        _MAX_SPLIT_DEPTH halvings; EmbeddingUnavailableError passes through and
        aborts the run, since then the endpoint itself is the problem.
        """
        try:
            vectors = embedder.embed_all(chunks, batch_size)
            run.embed_calls += math.ceil(len(chunks) / max(1, batch_size))
            return chunks, vectors, list(range(len(chunks)))
        except EmbeddingInputTooLongError:
            pass

        # The batch held at least one chunk above the model's context. Embed
        # one by one so the good chunks keep their text, and split the others.
        out_chunks: list[str] = []
        out_vectors: list[list[float]] = []
        origins: list[int] = []
        for origin, chunk in enumerate(chunks):
            pending: list[tuple[str, int]] = [(chunk, 0)]
            while pending:
                piece, depth = pending.pop(0)
                try:
                    vector = embedder.embed_all([piece], 1)
                    run.embed_calls += 1
                except EmbeddingInputTooLongError as exc:
                    halves = halve(piece)
                    if depth >= _MAX_SPLIT_DEPTH or len(halves) < 2:
                        raise _ChunkTooLongError(
                            f"a chunk of {len(piece)} characters stays above the "
                            f"context of the embedding model: {exc}"
                        ) from exc
                    pending[0:0] = [(half, depth + 1) for half in halves]
                    continue
                out_chunks.append(piece)
                out_vectors.extend(vector)
                origins.append(origin)
        return out_chunks, out_vectors, origins

    def _reconcile_access(
        self,
        writer: QdrantWriter,
        job: JobConfig,
        run: RunRow,
        state_row: DocumentRow,
        file: ScannedFile,
        source: str,
        *,
        dry_run: bool,
    ) -> None:
        """Bring the access fields of a known document up to date.

        A change of acl_tags, acl_users, acl_groups or acl_rules in jobs.yaml
        does not change a file, so the change detection would keep the old
        rights forever. The fields are rewritten in place instead, for the
        document and its embedded documents, without extraction or embedding.

        A row that is not indexed is reconciled as well: it may have points of
        an earlier version. Without any, the write matches nothing.
        """
        access = self._access_payload(job, run, file.rel_path)
        sha = access_sha(access)
        if state_row.rights_sha == sha:
            return
        if state_row.status == "indexed" or state_row.rights_sha is not None:
            self._access_updates[run.run_id] = self._access_updates.get(run.run_id, 0) + 1
        if dry_run:
            return
        sources = [source, *sorted(self._embedded_sources_in_state(job, source))]
        managed = (*ACCESS_FIELDS, *getattr(job.source, "item_fields", ()))
        writer.set_access(job.target.collection, job.id, sources, access, managed)
        for each in sources:
            row = state_row if each == source else self._state.get_document(job.id, each)
            if row is not None:
                row.rights_sha = sha
                self._state.upsert_document(row)

    def _index_embedded(
        self,
        writer: QdrantWriter,
        job: JobConfig,
        run: RunRow,
        file: ScannedFile,
        parent_source: str,
        parent_path: str,
        processed: ProcessedFile,
        params_sha: str,
        content_sha: str,
        model: str,
    ) -> set[str]:
        """Each attachment becomes its own document under parent!name."""
        produced: set[str] = set()
        current: set[str] = set()
        blocked = self._state.blocked_sources(job.id)
        for embedded in processed.embedded:
            embedded_source = f"{parent_source}!{embedded.name}"
            current.add(embedded_source)
            if embedded_source in blocked:
                continue
            chunks = cap_chunks(
                chunk_paragraphs(embedded.text, job.chunking.words, job.chunking.overlap),
                job.chunking.max_chars,
            )
            if not chunks:
                continue
            sub = ProcessedFile(
                status="ok",
                chunks=chunks,
                text=embedded.text,
                media_type=embedded.media_type,
                title=embedded.name,
                extraction="tika",
            )
            if self._index_document(
                writer,
                job,
                run,
                file,
                embedded_source,
                f"{parent_path}!{embedded.name}",
                chunks,
                sub,
                params_sha,
                content_sha,
                sha256_text(embedded.text),
                model,
            ):
                produced.add(embedded_source)

        # Attachments that existed before but are gone from the container now.
        stale = {
            source
            for source in self._embedded_sources_in_state(job, parent_source)
            if source not in current
        }
        for source in sorted(stale):
            writer.delete_by_source(job.target.collection, job.id, source)
            self._state.delete_document(job.id, source)
            run.docs_deleted += 1
            self.changes.removed(job, run.run_id, source)
        return produced

    def _embedded_sources_in_state(self, job: JobConfig, parent_source: str) -> set[str]:
        prefix = f"{parent_source}!"
        return {
            source
            for source in self._state.list_sources(job.id)
            if source.startswith(prefix)
        }

    # ── deletion phase ───────────────────────────────────────────────────────

    def _delete_vanished(
        self,
        writer: QdrantWriter,
        job: JobConfig,
        run: RunRow,
        collection: str,
        seen: set[str],
        force: bool,
    ) -> None:
        state_sources = self._state.list_sources(job.id)
        # Embedded documents vanish with their parent, never on their own.
        vanished = {
            source
            for source in state_sources - seen
            if source.split("!", 1)[0] not in seen
        }
        if not vanished:
            return
        decision = check_vanished_deletion(seen, state_sources, job.safety, force)
        if not decision.allowed:
            run.status = "aborted_guard"
            run.error = decision.reason
            self._state.add_event(run.run_id, "error", decision.reason or "guard")
            return
        for source in sorted(vanished):
            writer.delete_by_source(collection, job.id, source)
            self._state.delete_document(job.id, source)
            run.docs_deleted += 1
            self.changes.removed(job, run.run_id, source)

    # ── state row helper ─────────────────────────────────────────────────────

    def _save_row(
        self,
        job: JobConfig,
        run: RunRow,
        file: ScannedFile,
        source: str,
        status: str,
        params_sha: str,
        *,
        content_sha: str,
        text_sha: str | None = None,
        media_type: str | None = None,
        chunk_count: int = 0,
        last_error: str | None = None,
        rel_path: str | None = None,
        rights_sha: str | None = None,
        extraction: str | None = None,
    ) -> None:
        self._state.upsert_document(
            DocumentRow(
                job_id=job.id,
                collection=self._staging.get(run.run_id, job.target.collection),
                source=source,
                rel_path=rel_path or file.rel_path,
                size=file.size,
                mtime_ns=file.mtime_ns,
                content_sha=content_sha,
                text_sha=text_sha,
                params_sha=params_sha,
                media_type=media_type,
                chunk_count=chunk_count,
                status=status,  # type: ignore[arg-type]
                last_error=last_error,
                last_run_id=run.run_id,
                indexed_at=now_iso(),
                rights_sha=rights_sha,
                extraction=extraction,
            )
        )
