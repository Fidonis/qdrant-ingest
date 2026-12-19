"""Payload fields of the optional job features: document metadata and table rows."""

from catalog.schema import METADATA_PAYLOAD_KEYS, JobConfig
from extract import ProcessedFile


def option_payloads(
    job: JobConfig, processed: ProcessedFile, chunk_count: int
) -> list[dict[str, object]]:
    """Per chunk, the fields the job's options add to the payload (often none).

    Document properties go on every chunk of the document; table positions on
    the chunk they describe. A property the file does not record is left out,
    never written empty, so a range or match filter does not see a false value.
    A property a native source writes itself (an item field) is left to it.
    """
    item_fields = set(getattr(job.source, "item_fields", ()))
    shared: dict[str, object] = {
        METADATA_PAYLOAD_KEYS[name]: processed.document_meta[name]
        for name in job.document_metadata
        if name in processed.document_meta and METADATA_PAYLOAD_KEYS[name] not in item_fields
    }
    per_chunk = processed.chunk_payloads
    if per_chunk is None or len(per_chunk) != chunk_count or job.chunking.table is None:
        return [dict(shared) for _ in range(chunk_count)]
    return [{**shared, **fields} for fields in per_chunk]
