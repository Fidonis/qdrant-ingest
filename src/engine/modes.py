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
from pathlib import Path

from catalog.schema import JobConfig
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


def access_sha(access: dict[str, list[str]]) -> str | None:
    """Hash of a document's access fields; None when it has none.

    None matches the empty ``rights_sha`` of rows written before the column
    existed, so documents of jobs without access fields are never touched.
    """
    if not access:
        return None
    return sha256_bytes(json.dumps(access, sort_keys=True).encode("utf-8"))
