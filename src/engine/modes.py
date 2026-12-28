"""Hashes that drive the four-stage change detection.

Stage 1 compares (size, mtime_ns) — zero I/O. Stage 2 compares the file
hash, catching touch-only changes (a cache-volume loss resets every mtime;
without this stage that would re-embed the entire corpus). Stage 3 compares
the extracted-text hash, catching binary-level rewrites that leave the text
identical. Stage 4 — the params hash below — forces a re-embed whenever any
parameter that shapes chunks or vectors changes, no matter what stages 1–3
say.
"""

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from catalog.schema import METADATA_PAYLOAD_KEYS, JobConfig
from chunk import CHUNKER_VERSION
from config import Settings
from embed.sparse import SPARSE_MODEL


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def job_params_sha(job: JobConfig, settings: Settings) -> str:
    """Everything that changes chunk boundaries or vectors for unchanged input."""
    # The loader refuses to register an enabled job without a model, so a job
    # that reaches a run always has one.
    assert job.embedding.model is not None
    model = job.embedding.model
    parts: tuple[str, ...] = (
        model,
        job.chunking.strategy,
        str(job.chunking.words),
        str(job.chunking.overlap),
        str(CHUNKER_VERSION),
        settings.tika_ocr_language,
        settings.tika_pdf_ocr_strategy,
        str(settings.tika_sniff_unknown),
        str(settings.sheet_rows),
        str(settings.min_chars_per_page),
        str(job.expand_embedded),
    )
    # Appended only when set, so the hash of a job that uses none of them stays
    # what it was and an upgrade does not re-embed every document.
    if job.chunking.max_chars is not None:
        parts += (f"max_chars={job.chunking.max_chars}",)
    if job.extraction.engine != "tika":
        parts += (
            f"extraction={job.extraction.engine}",
            f"docling_ocr={settings.docling_ocr_languages}",
        )
    if job.target.hybrid:
        parts += (f"sparse={SPARSE_MODEL}",)
    return sha256_bytes("|".join(parts).encode("utf-8"))


def archive_params(params_sha: str, job: JobConfig, settings: Settings) -> str:
    """``params_sha`` of an archive that is expanded: it is read again once the
    limits change, which may have refused it, or the excludes its members obey."""
    options = (
        *job.filters.exclude,
        settings.archive_max_entries,
        settings.archive_max_bytes,
        settings.archive_max_ratio,
        job.filters.max_file_bytes or settings.max_file_bytes,
    )
    return sha256_bytes(f"{params_sha}|archive={options}".encode())


def access_sha(access: Mapping[str, object]) -> str | None:
    """Hash of a document's access fields; None when it has none.

    None matches the empty ``rights_sha`` of rows written before the column
    existed, so documents of jobs without access fields are never touched.
    """
    if not access:
        return None
    return sha256_bytes(json.dumps(access, sort_keys=True).encode("utf-8"))


def with_option_params(params_sha: str, job: JobConfig, *, tables: bool = True) -> str:
    """``params_sha`` extended by the options that change chunks or payload.

    Unchanged when none is set, so a job without them keeps its hash across an
    upgrade and nothing is re-embedded. ``tables`` says whether the file is chunked
    as a table: chunking.table re-indexes tables only, document_metadata every file.
    A property a native source writes itself (an item field, such as the sender of
    a mail) is rewritten in place like the access fields and does not count.
    """
    parts: list[str] = []
    if tables and job.chunking.table is not None:
        parts.append("table=" + job.chunking.table.model_dump_json())
    item_fields = set(getattr(job.source, "item_fields", ()))
    metadata = sorted(
        name for name in job.document_metadata if METADATA_PAYLOAD_KEYS[name] not in item_fields
    )
    if metadata:
        parts.append("metadata=" + ",".join(metadata))
    if not parts:
        return params_sha
    return sha256_bytes("|".join([params_sha, *parts]).encode("utf-8"))
