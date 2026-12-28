"""Routing: (extension, Tika media type) → extraction path → chunker.

The extension wins when both are known; the Tika-detected Content-Type is the
routing key only for unknown extensions (behind QI_TIKA_SNIFF_UNKNOWN).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from catalog.schema import ChunkingConfig, ExtractionConfig
from chunk import chunk_markdown, chunk_paragraphs, chunk_slides, chunk_spreadsheet_text
from chunk.cap import cap_chunks
from chunk.markdown import extract_markdown_title
from chunk.structured import chunk_structured_markdown
from config import Settings
from extract.docling import DoclingClient, DoclingError
from extract.metadata import document_properties
from extract.native import native_media_type, read_data_file, read_text_file
from extract.tika import EmbeddedDocument, TikaClient

FormatClass = Literal[
    "markdown",
    "plaintext",
    "data",
    "document",
    "spreadsheet_tika",
    "spreadsheet_text",
    "presentation",
    "web",
    "email",
    "image",
    "archive",
    "unknown",
]

_EXTENSION_CLASSES: dict[str, FormatClass] = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".mdx": "markdown",
    ".txt": "plaintext",
    ".log": "plaintext",
    ".rst": "plaintext",
    ".adoc": "plaintext",
    ".json": "data",
    ".yaml": "data",
    ".yml": "data",
    ".pdf": "document",
    ".doc": "document",
    ".docx": "document",
    ".odt": "document",
    ".rtf": "document",
    ".epub": "document",
    ".xlsx": "spreadsheet_tika",
    ".xls": "spreadsheet_tika",
    ".ods": "spreadsheet_tika",
    ".csv": "spreadsheet_text",
    ".tsv": "spreadsheet_text",
    ".pptx": "presentation",
    ".ppt": "presentation",
    ".odp": "presentation",
    ".html": "web",
    ".htm": "web",
    ".xml": "web",
    ".eml": "email",
    ".msg": "email",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".tiff": "image",
    ".zip": "archive",
    ".tar": "archive",
    ".gz": "archive",
    ".tgz": "archive",
    ".7z": "archive",
}

_NATIVE_CLASSES: frozenset[FormatClass] = frozenset(
    {"markdown", "plaintext", "data", "spreadsheet_text"}
)

# What docling-serve converts better than Tika: layout, headings and tables.
# Mail stays with Tika, which also returns the attachments (expand_embedded);
# XML stays with Tika, since docling reads only a few XML dialects.
_DOCLING_CLASSES: frozenset[FormatClass] = frozenset(
    {"document", "spreadsheet_tika", "presentation", "web", "image"}
)
_DOCLING_EXCLUDED_SUFFIXES = frozenset({".xml"})

Extractor = Literal["native", "tika", "docling"]

_MEDIA_TYPE_CLASSES: tuple[tuple[str, FormatClass], ...] = (
    ("application/pdf", "document"),
    ("wordprocessingml", "document"),
    ("msword", "document"),
    ("opendocument.text", "document"),
    ("rtf", "document"),
    ("epub", "document"),
    ("spreadsheetml", "spreadsheet_tika"),
    ("ms-excel", "spreadsheet_tika"),
    ("opendocument.spreadsheet", "spreadsheet_tika"),
    ("presentationml", "presentation"),
    ("ms-powerpoint", "presentation"),
    ("opendocument.presentation", "presentation"),
    ("text/html", "web"),
    ("xml", "web"),
    ("message/rfc822", "email"),
    ("image/", "image"),
    ("text/markdown", "markdown"),
    ("text/csv", "spreadsheet_text"),
    ("text/", "plaintext"),
)


def classify(rel_path: str) -> FormatClass:
    suffix = Path(rel_path).suffix.lower()
    return _EXTENSION_CLASSES.get(suffix, "unknown")


def class_for_media_type(media_type: str | None) -> FormatClass:
    if not media_type:
        return "unknown"
    lowered = media_type.lower()
    for needle, format_class in _MEDIA_TYPE_CLASSES:
        if needle in lowered:
            return format_class
    return "unknown"


@dataclass
class ProcessedFile:
    """Outcome of extraction plus chunking for one file."""

    status: Literal["ok", "no_text", "unsupported"]
    chunks: list[str] = field(default_factory=list)
    text: str = ""
    media_type: str | None = None
    title: str = ""
    format_class: FormatClass = "unknown"
    # Document properties (date, author) found in the file's metadata, and payload
    # fields per chunk (the table position of a row chunk); see engine.runner.
    document_meta: dict[str, str] = field(default_factory=dict)
    chunk_payloads: list[dict[str, object]] | None = None
    embedded: list[EmbeddedDocument] = field(default_factory=list)
    # Which extractor produced `text`, and anything the run log should show
    # (a docling failure that fell back to Tika).
    extraction: Extractor = "native"
    notes: list[str] = field(default_factory=list)
    # Offset in `text` at which each page starts, for paged formats (PDF); the
    # runner turns it into page_start / page_end per chunk.
    page_starts: list[int] | None = None
    # What the extractor could not read of a document it did return text for.
    problems: list[str] = field(default_factory=list)


# Formats whose extraction reports page boundaries. Only PDF: the text Tika
# returns as XHTML was checked to be identical to its plain text for PDF alone.
_PAGED_SUFFIXES = frozenset({".pdf"})


def _is_paged(rel_path: str) -> bool:
    return Path(rel_path).suffix.lower() in _PAGED_SUFFIXES


def _chunk_for(
    format_class: FormatClass,
    text: str,
    title: str,
    chunking: ChunkingConfig,
    settings: Settings,
    extraction: Extractor = "tika",
) -> list[str]:
    strategy = chunking.strategy
    if strategy == "auto" and extraction == "docling":
        # docling-serve returns markdown for every format it converts. Its tables
        # must keep one row per line and their header, which the word window of
        # the markdown chunker would flatten.
        return chunk_structured_markdown(text, chunking.words, chunking.overlap)
    if strategy == "auto":
        if format_class == "markdown":
            strategy = "markdown"
        elif format_class in {"spreadsheet_tika", "spreadsheet_text"}:
            strategy = "sheet_rows"
        elif format_class == "presentation":
            strategy = "slide"
        else:
            strategy = "paragraph"

    if strategy == "markdown":
        return chunk_markdown(text, chunking.words, chunking.overlap)
    if strategy == "sheet_rows":
        return chunk_spreadsheet_text(text, settings.sheet_rows)
    if strategy == "slide":
        return chunk_slides(text, chunking.words, deck_title=title or None)
    return chunk_paragraphs(text, chunking.words, chunking.overlap)


def _use_docling(
    format_class: FormatClass,
    rel_path: str,
    extraction: ExtractionConfig | None,
    docling: DoclingClient | None,
) -> bool:
    return (
        extraction is not None
        and extraction.engine == "docling"
        and docling is not None
        and format_class in _DOCLING_CLASSES
        and Path(rel_path).suffix.lower() not in _DOCLING_EXCLUDED_SUFFIXES
    )


def process_file(
    path: Path,
    rel_path: str,
    chunking: ChunkingConfig,
    settings: Settings,
    tika: TikaClient,
    *,
    extraction: ExtractionConfig | None = None,
    docling: DoclingClient | None = None,
) -> ProcessedFile:
    """Extract and chunk one file. TikaError propagates to the caller, which
    records the document as failed_extract; so does DoclingError when the job
    turned the fallback to Tika off."""
    format_class = classify(rel_path)
    extractor: Extractor = "native"
    notes: list[str] = []

    if format_class == "archive":
        return ProcessedFile(status="unsupported", format_class=format_class, notes=notes)

    media_type: str | None = None
    title: str | None = None
    pages: int | None = None
    page_starts: list[int] | None = None
    embedded: list[EmbeddedDocument] = []
    metadata: dict[str, Any] = {}
    problems: list[str] = []

    if format_class == "unknown":
        if not settings.tika_sniff_unknown:
            return ProcessedFile(status="unsupported", format_class=format_class, notes=notes)
        result = tika.extract(path, rel_path.rsplit("/", 1)[-1])
        sniffed = class_for_media_type(result.media_type)
        if sniffed in {"unknown", "archive"}:
            return ProcessedFile(
                status="unsupported",
                media_type=result.media_type,
                format_class="unknown",
                extraction="tika",
            )
        format_class = sniffed
        text = result.text
        media_type = result.media_type
        title = result.title
        pages = result.pages
        embedded = result.embedded
        metadata = result.metadata
        problems = result.exceptions
        extractor = "tika"
    elif format_class in _NATIVE_CLASSES:
        text = (
            read_data_file(path) if format_class == "data" else read_text_file(path)
        )
        media_type = native_media_type(path.suffix)
    else:
        filename = rel_path.rsplit("/", 1)[-1]
        result = None
        if _use_docling(format_class, rel_path, extraction, docling):
            assert docling is not None and extraction is not None
            try:
                result = docling.convert(path, filename)
                extractor = "docling"
            except DoclingError as exc:
                if not extraction.fallback:
                    raise
                notes.append(f"docling failed, extracted with tika instead: {exc}")
        if result is None:
            result = tika.extract(path, filename, pages=_is_paged(rel_path))
            extractor = "tika"
        text = result.text
        media_type = result.media_type
        title = result.title
        pages = result.pages
        page_starts = result.page_starts
        embedded = result.embedded
        metadata = result.metadata
        problems = result.exceptions

    resolved_title = title or extract_markdown_title(text) or Path(rel_path).stem

    if not text.strip():
        return ProcessedFile(
            status="no_text",
            media_type=media_type,
            title=resolved_title,
            format_class=format_class,
            extraction=extractor,
            notes=notes,
            problems=problems,
            embedded=embedded,
        )

    # Scanned-PDF heuristic: hardly any text per page means the content is
    # pixels, not glyphs. Only OCR (the -full Tika image) could change that.
    if (
        extractor == "tika"
        and format_class == "document"
        and media_type is not None
        and "pdf" in media_type.lower()
        and len(text) / max(1, pages or 1) < settings.min_chars_per_page
    ):
        return ProcessedFile(
            status="no_text",
            text=text,
            media_type=media_type,
            title=resolved_title,
            format_class=format_class,
            extraction=extractor,
            notes=notes,
            problems=problems,
        )

    chunks = cap_chunks(
        _chunk_for(format_class, text, resolved_title, chunking, settings, extractor),
        chunking.max_chars,
    )
    if not chunks:
        return ProcessedFile(
            status="no_text",
            text=text,
            media_type=media_type,
            title=resolved_title,
            format_class=format_class,
            extraction=extractor,
            notes=notes,
            problems=problems,
            embedded=embedded,
        )

    return ProcessedFile(
        status="ok",
        chunks=chunks,
        text=text,
        media_type=media_type,
        title=resolved_title,
        format_class=format_class,
        extraction=extractor,
        notes=notes,
        problems=problems,
        embedded=embedded,
        document_meta=document_properties(metadata),
        page_starts=page_starts,
    )
