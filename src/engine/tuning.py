"""Chunk preview and sandbox ingest: trying chunking and extraction settings
on sample files.

Both work on files of a job as its last sync left them (or, for a local
source, as they are) and never touch the job's collection, its state rows or
its run history.

- The **preview** extracts and chunks a few files with a parameter variant
  (chunking and extraction) and returns the chunks. Nothing is embedded or
  written.
- A **sandbox** goes one step further: the same chunks are embedded with the
  job's model and written to a temporary collection ``_tune_<id>`` on the job's
  connection, with the job's access fields on every point, so a search can be
  tried against them under the same rights. A job whose source derives rights
  per folder (a rights provider) gets empty ``acl_users`` and ``acl_groups``
  instead: readable by nobody, never by more people than the target. A
  request may name the sandbox's readers explicitly (``readers``); every point
  then lists exactly them, whatever the job's rights are. The
  collection's meta record holds the target collection's ``data_class`` (so a
  search side treats the sandbox like the collection it stands for) and the
  sandbox's own record: status, counts and when it expires. A background sweep
  removes expired sandboxes; it reads the meta records, so a restart forgets
  nothing.

The leading underscore keeps the name out of reach of jobs (a job's collection
must start with a letter or a digit), like the other system collections.
"""

import copy
import logging
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from qdrant_client.models import PointStruct

from catalog.loader import DOCLING_NOT_CONFIGURED
from catalog.schema import (
    ACCESS_FIELDS,
    ChunkingConfig,
    ExtractionConfig,
    FiltersConfig,
    JobConfig,
    LocalSource,
)
from chunk.pages import page_ranges
from config import Settings
from embed.client import EmbedderProtocol
from embed.data_class import resolve_data_class
from engine.options import option_payloads
from extract import (
    DoclingClient,
    DoclingError,
    ProcessedFile,
    TikaClient,
    TikaError,
    process_file,
)
from extract.tables import apply_table_options
from sources import ScannedFile, scan_tree
from sources.native import NativeItems, is_native, load_items
from state import now_iso
from store import HybridUnsupportedError, QdrantWriter, point_id, point_vector

log = logging.getLogger("engine.tuning")

SANDBOX_PREFIX = "_tune_"
# The field of the meta record that marks (and describes) a sandbox.
SANDBOX_FIELD = "sandbox"
DATA_CLASS_FIELD = "data_class"

MAX_SAMPLE_FILES = 10
MAX_PREVIEW_CHUNKS = 500
MAX_SANDBOX_CHUNKS = 5000
MAX_SANDBOXES = 5
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 86_400


class TuningError(Exception):
    """A preview or sandbox request that cannot be served; ``status`` is the
    HTTP status the REST layer answers with."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


class UnknownSandboxError(Exception):
    """No sandbox with this id exists (any more)."""


@dataclass
class _Sample:
    job: JobConfig
    chunking: ChunkingConfig
    extraction: ExtractionConfig
    files: list[ScannedFile]
    # Per-document fields of a native source (sources.native): the real name
    # and path of a file cached by id, mail headers.
    items: NativeItems = field(default_factory=NativeItems)

    def display_name(self, rel_path: str) -> str:
        """The name extraction sees: a native source's real file name, if it has one."""
        name = self.items.fields.get(rel_path, {}).get("item_name")
        return name if isinstance(name, str) and name else rel_path


def _scan_root(job: JobConfig, settings: Settings) -> Path:
    if isinstance(job.source, LocalSource):
        return Path(job.source.path)
    return Path(settings.cache_dir) / job.source.label


def effective_chunking(job: JobConfig, variant: Mapping[str, Any] | None) -> ChunkingConfig:
    """The job's chunking with the fields the variant sets laid over it."""
    if not variant:
        return job.chunking
    try:
        return ChunkingConfig.model_validate({**job.chunking.model_dump(), **variant})
    except ValidationError as exc:
        problems = "; ".join(error["msg"] for error in exc.errors())
        raise TuningError(f"chunking: {problems}") from exc


def effective_extraction(
    job: JobConfig, variant: Mapping[str, Any] | None, *, docling_configured: bool
) -> ExtractionConfig:
    """The job's extraction with the fields the variant sets laid over it.

    docling is refused unless it is configured, exactly as the job loader
    refuses it in a job.
    """
    extraction = job.extraction
    if variant:
        try:
            extraction = ExtractionConfig.model_validate(
                {**job.extraction.model_dump(), **variant}
            )
        except ValidationError as exc:
            problems = "; ".join(error["msg"] for error in exc.errors())
            raise TuningError(f"extraction: {problems}") from exc
    if extraction.engine == "docling" and not docling_configured:
        raise TuningError(DOCLING_NOT_CONFIGURED)
    return extraction


def derives_rights(job: JobConfig) -> bool:
    """True when the job's rights come from its source system at run time.

    Such rights are not in the catalog, so ``TargetConfig.access_payload``
    would hand the sandbox the job-wide lists, wider than the per-folder
    rights of the target collection.
    """
    # rights_provider is Nextcloud's; a graph source maps its rights with its
    # items during the sync, which the sandbox does not take over either.
    return job.rights_provider is not None or getattr(job.source, "rights", None) is not None


def normalized_readers(readers: Mapping[str, Any] | None) -> dict[str, list[str]] | None:
    """The explicit readers of a sandbox, sorted and de-duplicated; None when
    the request names none. A reader list without a user and a group would
    make the sandbox readable by nobody by accident, so it is refused."""
    if readers is None:
        return None
    users = sorted({str(name).strip() for name in readers.get("users") or []} - {""})
    groups = sorted({str(name).strip() for name in readers.get("groups") or []} - {""})
    if not users and not groups:
        raise TuningError("readers: name at least one user or group")
    return {"users": users, "groups": groups}


def sandbox_access(
    job: JobConfig, rel_path: str, readers: Mapping[str, list[str]] | None = None
) -> dict[str, list[str]]:
    """The access fields of a sandbox point: the explicit readers, the job's,
    or nobody's (fail closed)."""
    if readers is not None:
        # Exactly the named readers, in place of the job's or a provider's
        # rights; the job's tags stay, as they do in every other case.
        payload: dict[str, list[str]] = {}
        if job.target.acl_tags:
            payload["acl_tags"] = list(job.target.acl_tags)
        payload["acl_users"] = list(readers.get("users", []))
        payload["acl_groups"] = list(readers.get("groups", []))
        return payload
    if not derives_rights(job):
        # The rights of the job, as a run would write them for this file.
        return job.target.access_payload(rel_path)
    payload = {}
    if job.target.acl_tags:
        payload["acl_tags"] = list(job.target.acl_tags)
    # Both lists present and empty: the consumer reads that as "nobody".
    payload["acl_users"] = []
    payload["acl_groups"] = []
    return payload


def _spread(files: list[ScannedFile], count: int) -> list[ScannedFile]:
    """``count`` files spread evenly over the (sorted) scan, so a sample is not
    just the first folder."""
    if len(files) <= count:
        return files
    step = len(files) / count
    return [files[int(i * step)] for i in range(count)]


def sandbox_collection(sandbox_id: str) -> str:
    return f"{SANDBOX_PREFIX}{sandbox_id}"


class TuningService:
    def __init__(
        self,
        settings: Settings,
        tika: TikaClient,
        embedder_factory: Callable[[str, str], EmbedderProtocol],
        writer_for: Callable[[str], QdrantWriter],
        connection_names: Callable[[], set[str]],
        *,
        docling: DoclingClient | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
    ) -> None:
        self._settings = settings
        self._tika = tika
        self._docling = docling
        self._embedder_factory = embedder_factory
        self._writer_for = writer_for
        self._connection_names = connection_names
        self._clock = clock
        self._lock = threading.Lock()
        # Sandboxes being built by this process: id -> thread.
        self._building: dict[str, threading.Thread] = {}

    # ── sampling ─────────────────────────────────────────────────────────────

    def _sample(
        self,
        job: JobConfig,
        files: list[str],
        sample: int,
        variant: Mapping[str, Any] | None,
        extraction: Mapping[str, Any] | None = None,
    ) -> _Sample:
        if len(files) > MAX_SAMPLE_FILES:
            raise TuningError(f"at most {MAX_SAMPLE_FILES} files per request")
        chunking = effective_chunking(job, variant)
        extraction_config = effective_extraction(
            job, extraction, docling_configured=self._docling is not None
        )
        native = is_native(job.source)
        # A native source is cached by id and filtered on its real paths while
        # syncing, as in a run; its fields come from the last sync's manifest.
        scanned = scan_tree(
            _scan_root(job, self._settings), FiltersConfig() if native else job.filters
        )
        if not scanned:
            raise TuningError(
                f"job '{job.id}' has no files to sample; a remote source needs one run "
                "(or a dry run) first, which syncs its files",
                status=409,
            )
        if files:
            # Only names the scan yields, so a request can never reach a path the
            # job itself would not read.
            by_path = {file.rel_path: file for file in scanned}
            unknown = [name for name in files if name not in by_path]
            if unknown:
                raise TuningError(
                    "not among the job's files: " + ", ".join(sorted(unknown)[:10])
                )
            chosen = [by_path[name] for name in dict.fromkeys(files)]
        else:
            chosen = _spread(scanned, max(1, min(sample, MAX_SAMPLE_FILES)))
        return _Sample(
            job=job,
            chunking=chunking,
            extraction=extraction_config,
            files=chosen,
            items=load_items(job, self._settings) if native else NativeItems(),
        )

    def _process(self, sample: _Sample, file: ScannedFile) -> tuple[ProcessedFile | None, str]:
        """Extract and chunk one file; (None, reason) when it yields nothing."""
        max_bytes = sample.job.filters.max_file_bytes or self._settings.max_file_bytes
        if file.size > max_bytes:
            return None, "too_large"
        try:
            processed = process_file(
                file.abs_path,
                sample.display_name(file.rel_path),
                sample.chunking,
                self._settings,
                self._tika,
                extraction=sample.extraction,
                docling=self._docling,
            )
        except (TikaError, DoclingError) as exc:
            return None, f"failed_extract: {exc}"
        # The same row chunks a run writes when the job (or the variant) sets
        # chunking.table.
        processed = apply_table_options(
            processed, sample.display_name(file.rel_path), sample.chunking
        )
        if processed.status != "ok":
            return processed, processed.status
        return processed, "ok"

    # ── preview ──────────────────────────────────────────────────────────────

    def preview(
        self,
        job: JobConfig,
        *,
        files: list[str],
        sample: int,
        chunking: Mapping[str, Any] | None,
        max_chunks: int,
        extraction: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        chosen = self._sample(job, files, sample, chunking, extraction)
        limit = max(1, min(max_chunks, MAX_PREVIEW_CHUNKS))
        results: list[dict[str, Any]] = []
        sizes: list[int] = []
        for file in chosen.files:
            processed, status = self._process(chosen, file)
            entry: dict[str, Any] = {
                "rel_path": file.rel_path,
                "size": file.size,
                "status": status if ":" not in status else status.split(":", 1)[0],
                "error": status.split(": ", 1)[1] if ":" in status else None,
                "media_type": processed.media_type if processed else None,
                "extraction": processed.extraction if processed else None,
                "notes": list(processed.notes) if processed else [],
                "chunk_count": 0,
                "truncated": False,
                "chunks": [],
            }
            if processed is not None and status == "ok":
                pages = page_ranges(processed.text, processed.page_starts or [], processed.chunks)
                entry["chunk_count"] = len(processed.chunks)
                entry["truncated"] = len(processed.chunks) > limit
                for index, chunk in enumerate(processed.chunks[:limit]):
                    page = pages[index]
                    entry["chunks"].append(
                        {
                            "index": index,
                            "text": chunk,
                            "chars": len(chunk),
                            "words": len(chunk.split()),
                            "page_start": page[0] if page else None,
                            "page_end": page[1] if page else None,
                        }
                    )
                sizes.extend(len(chunk) for chunk in processed.chunks)
            results.append(entry)
        self._clear_docling(chosen)
        return {
            "job_id": job.id,
            "chunking": chosen.chunking.model_dump(),
            "extraction": chosen.extraction.model_dump(),
            "files": results,
            "summary": {
                "files": len(results),
                "chunks": len(sizes),
                "min_chars": min(sizes) if sizes else 0,
                "max_chars": max(sizes) if sizes else 0,
                "avg_chars": round(sum(sizes) / len(sizes)) if sizes else 0,
            },
        }

    # ── sandboxes ────────────────────────────────────────────────────────────

    def create_sandbox(
        self,
        job: JobConfig,
        *,
        files: list[str],
        sample: int,
        chunking: Mapping[str, Any] | None,
        ttl_seconds: int,
        extraction: Mapping[str, Any] | None = None,
        readers: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
            raise TuningError(
                f"ttl_seconds must lie between {MIN_TTL_SECONDS} and {MAX_TTL_SECONDS}"
            )
        explicit_readers = normalized_readers(readers)
        chosen = self._sample(job, files, sample, chunking, extraction)
        self.cleanup()
        if len(self.list_sandboxes()) >= MAX_SANDBOXES:
            raise TuningError(
                f"at most {MAX_SANDBOXES} sandboxes at a time; delete one first", status=409
            )
        writer = self._writer_for(job.target.connection)
        if job.target.hybrid:
            try:
                writer.check_hybrid_support()
            except HybridUnsupportedError as exc:
                raise TuningError(str(exc), status=409) from exc
        sandbox_id = uuid.uuid4().hex[:12]
        collection = sandbox_collection(sandbox_id)
        now = self._clock()
        target_meta = writer.read_meta_if_present(job.target.collection) or {}
        record: dict[str, Any] = {
            "id": sandbox_id,
            "job_id": job.id,
            "target_collection": job.target.collection,
            "connection": job.target.connection,
            "status": "building",
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
            "chunking": chosen.chunking.model_dump(),
            "extraction": chosen.extraction.model_dump(),
            "hybrid": job.target.hybrid,
            # "readers": exactly the readers the request named; "job": the
            # job's access fields; "none": readable by nobody, since the job
            # derives its rights per folder at run time.
            "rights": (
                "readers"
                if explicit_readers is not None
                else "none" if derives_rights(job) else "job"
            ),
            "readers": explicit_readers,
            "files": [file.rel_path for file in chosen.files],
            "documents": 0,
            "chunks": 0,
            # One entry per indexed document: which extractor produced it.
            "indexed": [],
            "skipped": [],
            "error": None,
        }
        meta: dict[str, Any] = {SANDBOX_FIELD: record}
        if DATA_CLASS_FIELD in target_meta:
            # The class of the collection the sandbox stands for: a search side
            # (and the embedding requests) treat its contents the same way.
            meta[DATA_CLASS_FIELD] = target_meta[DATA_CLASS_FIELD]
        # The record exists before the collection, so the sweep can always find
        # (and remove) what a crash in between leaves behind.
        writer.write_meta_record(collection, meta)
        # Taken before the build starts: the build updates `meta` as it goes.
        created = self._view(copy.deepcopy(meta))
        thread = threading.Thread(
            target=self._build,
            args=(writer, chosen, collection, meta, resolve_data_class(target_meta or None)),
            name=f"sandbox-{sandbox_id}",
            daemon=True,
        )
        with self._lock:
            self._building[sandbox_id] = thread
        thread.start()
        return created

    def _build(
        self,
        writer: QdrantWriter,
        sample: _Sample,
        collection: str,
        meta: dict[str, Any],
        data_class: str,
    ) -> None:
        record: dict[str, Any] = meta[SANDBOX_FIELD]
        job = sample.job
        try:
            assert job.embedding.model is not None  # guaranteed by the loader
            model = job.embedding.model
            embedder = self._embedder_factory(model, data_class)
            vector_dim = embedder.probe_dimension()
            meta.update({"embedding_model": model, "vector_dimension": vector_dim})
            writer.write_meta_record(collection, meta)
            writer.ensure_collection(collection, vector_dim, model, hybrid=job.target.hybrid)
            batch_size = job.embedding.batch_size or self._settings.embed_batch_size
            total = 0
            for file in sample.files:
                processed, status = self._process(sample, file)
                if processed is None or status != "ok":
                    record["skipped"].append({"rel_path": file.rel_path, "reason": status})
                    continue
                chunks = processed.chunks
                if total + len(chunks) > MAX_SANDBOX_CHUNKS:
                    record["skipped"].append(
                        {"rel_path": file.rel_path, "reason": "sandbox chunk limit reached"}
                    )
                    continue
                vectors = embedder.embed_all(chunks, batch_size)
                writer.upsert_points(
                    collection,
                    self._points(
                        job,
                        record["id"],
                        collection,
                        file,
                        processed,
                        chunks,
                        vectors,
                        readers=record.get("readers"),
                        items=sample.items,
                    ),
                )
                record["documents"] += 1
                record["indexed"].append(
                    {
                        "rel_path": file.rel_path,
                        "extraction": processed.extraction,
                        "chunks": len(chunks),
                        "notes": list(processed.notes),
                    }
                )
                total += len(chunks)
                record["chunks"] = total
            record["status"] = "ready"
        except Exception as exc:
            log.exception("sandbox %s failed", record["id"])
            record["status"] = "failed"
            record["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            self._clear_docling(sample)
            with self._lock:
                self._building.pop(record["id"], None)
        try:
            writer.write_meta_record(collection, meta)
        except Exception:
            log.exception("sandbox %s: recording its state failed", record["id"])

    def _points(
        self,
        job: JobConfig,
        sandbox_id: str,
        collection: str,
        file: ScannedFile,
        processed: ProcessedFile,
        chunks: list[str],
        vectors: list[list[float]],
        *,
        readers: Mapping[str, list[str]] | None = None,
        items: NativeItems | None = None,
    ) -> list[PointStruct]:
        source = job.source_uri(file.rel_path)
        # A native source's own fields (real name and path, mail headers) as a run
        # writes them; never its rights, which sandbox_access decides.
        item = {
            key: value
            for key, value in (items.overlay(file.rel_path) if items else {}).items()
            if key not in ACCESS_FIELDS
        }
        file_name = file.rel_path.rsplit("/", 1)[-1]
        access: dict[str, Any] = {**item, **sandbox_access(job, file.rel_path, readers)}
        pages = page_ranges(processed.text, processed.page_starts or [], chunks)
        extras = option_payloads(job, processed, len(chunks))
        ingested_at = now_iso()
        points = []
        for index, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True)):
            payload: dict[str, object] = {
                "text": chunk,
                "source": source,
                "ingest_job": job.id,
                "ingest_run": sandbox_id,
                "collection": collection,
                "title": processed.title,
                "file_name": file_name,
                "rel_path": file.rel_path,
                "source_label": job.source.label,
                "chunk_index": index,
                "total_chunks": len(chunks),
                "file_type": Path(file_name).suffix.lstrip(".").lower(),
                "media_type": processed.media_type,
                "file_size": file.size,
                "ingested_at": ingested_at,
                "embedding_model": job.embedding.model,
                "extraction": processed.extraction,
            }
            page = pages[index]
            if page is not None:
                payload["page_start"], payload["page_end"] = page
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
        return points

    def _clear_docling(self, sample: _Sample) -> None:
        """Drop results of docling tasks given up on, as a run does at its end."""
        if self._docling is not None and sample.extraction.engine == "docling":
            self._docling.clear_stale_results(self._settings.docling_timeout + 60.0)

    # ── reading and removing ─────────────────────────────────────────────────

    def _records(self) -> list[tuple[QdrantWriter, dict[str, Any]]]:
        found: list[tuple[QdrantWriter, dict[str, Any]]] = []
        for name in sorted(self._connection_names()):
            try:
                writer = self._writer_for(name)
                records = writer.meta_records()
            except Exception:
                log.warning("sandboxes on connection '%s' cannot be read", name, exc_info=True)
                continue
            for meta in records:
                if isinstance(meta.get(SANDBOX_FIELD), dict):
                    found.append((writer, meta))
        return found

    def _view(self, meta: dict[str, Any]) -> dict[str, Any]:
        record: dict[str, Any] = dict(meta[SANDBOX_FIELD])
        return {
            **record,
            "collection": sandbox_collection(str(record["id"])),
            "data_class": meta.get(DATA_CLASS_FIELD),
            "embedding_model": meta.get("embedding_model"),
        }

    def list_sandboxes(self) -> list[dict[str, Any]]:
        views = [self._view(meta) for _writer, meta in self._records()]
        return sorted(views, key=lambda view: str(view.get("created_at")))

    def get_sandbox(self, sandbox_id: str) -> dict[str, Any]:
        for _writer, meta in self._records():
            if meta[SANDBOX_FIELD].get("id") == sandbox_id:
                return self._view(meta)
        raise UnknownSandboxError(sandbox_id)

    def delete_sandbox(self, sandbox_id: str) -> None:
        for writer, meta in self._records():
            if meta[SANDBOX_FIELD].get("id") == sandbox_id:
                self._remove(writer, sandbox_id)
                return
        raise UnknownSandboxError(sandbox_id)

    def _remove(self, writer: QdrantWriter, sandbox_id: str) -> None:
        collection = sandbox_collection(sandbox_id)
        writer.delete_collection(collection)
        writer.delete_meta_record(collection)

    def cleanup(self) -> int:
        """Remove every sandbox whose time is up; returns how many."""
        now = self._clock()
        removed = 0
        for writer, meta in self._records():
            record = meta[SANDBOX_FIELD]
            sandbox_id = str(record.get("id", ""))
            try:
                expires = datetime.fromisoformat(str(record.get("expires_at")))
            except ValueError:
                expires = now  # unreadable: treat as expired
            if expires > now:
                continue
            with self._lock:
                building = sandbox_id in self._building
            if building:
                continue  # the build writes its record last; next sweep
            try:
                self._remove(writer, sandbox_id)
                removed += 1
                log.info("removed expired sandbox %s", sandbox_id)
            except Exception:
                log.warning("removing sandbox %s failed", sandbox_id, exc_info=True)
        return removed
