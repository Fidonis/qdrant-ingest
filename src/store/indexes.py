"""Payload indexes required by the ingestion and RBAC contracts.

Index creation lives inside ensure_collection and runs on every call because
delete_collection (full_scope: collection) destroys indexes with the
collection — and create_payload_index is idempotent.
"""

from typing import TYPE_CHECKING

from qdrant_client import QdrantClient
from qdrant_client.models import (
    PayloadSchemaType,
    TextIndexParams,
    TextIndexType,
    TokenizerType,
)

if TYPE_CHECKING:
    from catalog.schema import JobConfig

# source: list_documents facets on it. ingest_job / ingest_run: job scoping
# and the generation sweep. acl_tags: doc_policy MatchAny filtering.
# acl_users / acl_groups: the identity filter of qdrant-mcp-rbac.
PAYLOAD_INDEX_FIELDS: tuple[str, ...] = (
    "source",
    "ingest_job",
    "ingest_run",
    "acl_tags",
    "acl_users",
    "acl_groups",
)


# The chunk text, searched by the keyword search of qdrant-mcp-rbac.
TEXT_FIELD = "text"


def ensure_payload_indexes(client: QdrantClient, collection: str) -> None:
    for field in PAYLOAD_INDEX_FIELDS:
        client.create_payload_index(
            collection_name=collection,
            field_name=field,
            field_schema=PayloadSchemaType.KEYWORD,
            wait=True,
        )


def ensure_text_index(client: QdrantClient, collection: str) -> bool:
    """The full-text index on the chunk text; True when it was created.

    With it a keyword search finds whole words in any order, without it only the
    exact character sequence. An index that exists is left as it is, whoever made
    it: replacing one rebuilds it over the whole collection.
    """
    info = client.get_collection(collection)
    if TEXT_FIELD in (getattr(info, "payload_schema", None) or {}):
        return False
    client.create_payload_index(
        collection_name=collection,
        field_name=TEXT_FIELD,
        field_schema=TextIndexParams(
            type=TextIndexType.TEXT,
            tokenizer=TokenizerType.WORD,
            lowercase=True,
            phrase_matching=True,
        ),
        wait=True,
    )
    return True


def option_index_fields(job: "JobConfig") -> dict[str, PayloadSchemaType]:
    """Indexes for the payload fields a job's options write, so they can be filtered.

    Created only for jobs that use the options: a collection without them keeps
    exactly the indexes it had.
    """
    fields: dict[str, PayloadSchemaType] = {}
    if "date" in job.document_metadata:
        fields["document_date"] = PayloadSchemaType.DATETIME
    if "author" in job.document_metadata:
        fields["document_author"] = PayloadSchemaType.KEYWORD
    if job.chunking.table is not None:
        fields["table_sheet"] = PayloadSchemaType.KEYWORD
        fields["table_row"] = PayloadSchemaType.INTEGER
        fields["table_group"] = PayloadSchemaType.KEYWORD
    return fields
