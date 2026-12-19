"""Text extraction: Tika client, native readers, and the format router."""

from extract.docling import DoclingClient, DoclingError
from extract.router import ProcessedFile, classify, process_file
from extract.tika import ExtractionResult, TikaClient, TikaError

__all__ = [
    "DoclingClient",
    "DoclingError",
    "ExtractionResult",
    "ProcessedFile",
    "TikaClient",
    "TikaError",
    "classify",
    "process_file",
]
