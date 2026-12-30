"""The Qdrant writer.

Writes points directly over the Qdrant API with the service's api-key: the
`_collection_meta` record must be written on every ingest, and system
collections are rejected by the MCP layer's mutation tools by design — so
ingestion cannot go through MCP.

All delete operations are payload-filter based (never id lookups); see
store/ids.py for why that is load-bearing.
"""

import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import (
    Distance,
    Document,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchAny,
    MatchValue,
    Modifier,
    PayloadSchemaType,
    PointStruct,
    SparseVectorParams,
    VectorParams,
    VectorStruct,
)

from embed.sparse import MIN_QDRANT_VERSION, SPARSE_MODEL, SPARSE_VECTOR_NAME, supports_bm25
from store.indexes import ensure_payload_indexes, ensure_text_index
from store.meta import META_VECTOR, make_meta_point, meta_point_id


class DimensionMismatchError(RuntimeError):
    """The collection exists with a different vector dimension."""


class ModelMismatchError(RuntimeError):
    """The collection's meta record names a different embedding model."""


class HybridMismatchError(RuntimeError):
    """The collection has (or lacks) the sparse vector the job asks for."""


class HybridUnsupportedError(RuntimeError):
    """The Qdrant server cannot compute BM25 vectors itself."""


def point_vector(dense: list[float], text: str, *, hybrid: bool) -> VectorStruct:
    """The vector of one chunk's point.

    Dense-only: the plain list, exactly as before. Hybrid: the dense vector
    under the unnamed default name ("") and, next to it, the chunk text for
    Qdrant's built-in BM25 model, which computes the sparse vector on the
    server (see embed.sparse).
    """
    if not hybrid:
        return dense
    return {"": dense, SPARSE_VECTOR_NAME: Document(text=text, model=SPARSE_MODEL)}


def _sparse_config(hybrid: bool) -> dict[str, SparseVectorParams] | None:
    # Qdrant weighs every term by its inverse document frequency itself, so the
    # points carry only the term-frequency part (see embed.sparse).
    if not hybrid:
        return None
    return {SPARSE_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF)}


def _job_filter(job_id: str) -> FieldCondition:
    return FieldCondition(key="ingest_job", match=MatchValue(value=job_id))


class QdrantWriter:
    """Collection lifecycle plus scoped, generation-tagged writes."""

    def __init__(self, client: QdrantClient, meta_collection: str) -> None:
        self._client = client
        self._meta_collection = meta_collection

    @property
    def client(self) -> QdrantClient:
        return self._client

    @property
    def meta_collection(self) -> str:
        return self._meta_collection

    # ── readiness ────────────────────────────────────────────────────────────

    def wait_ready(self, retries: int = 30, delay_seconds: float = 3.0) -> bool:
        for _attempt in range(retries):
            if self.ping():
                return True
            time.sleep(delay_seconds)
        return False

    def ping(self) -> bool:
        try:
            self._client.get_collections()
        except Exception:  # noqa: BLE001 - any transport failure means "not ready"
            return False
        return True

    # ── collection lifecycle ─────────────────────────────────────────────────

    def collection_names(self) -> set[str]:
        return {c.name for c in self._client.get_collections().collections}

    def collection_dimension(self, collection: str) -> int:
        info = self._client.get_collection(collection)
        vectors = info.config.params.vectors
        assert isinstance(vectors, VectorParams)  # unnamed default vector only
        return int(vectors.size)

    def has_sparse_vector(self, collection: str) -> bool:
        """True when the collection was created for hybrid retrieval."""
        sparse = self._client.get_collection(collection).config.params.sparse_vectors
        return sparse is not None and SPARSE_VECTOR_NAME in sparse

    def check_hybrid_support(self) -> None:
        """Refuse a hybrid collection on a Qdrant without the built-in BM25 model."""
        version = str(self._client.info().version)
        if not supports_bm25(version):
            minimum = ".".join(str(part) for part in MIN_QDRANT_VERSION)
            raise HybridUnsupportedError(
                f"target.hybrid needs Qdrant {minimum} or later, which computes the "
                f"'{SPARSE_MODEL}' sparse vectors on the server; this Qdrant is {version}"
            )

    def _create(self, collection: str, vector_dim: int, hybrid: bool) -> None:
        # A dense-only collection is created exactly as before: no sparse key at all.
        sparse = _sparse_config(hybrid)
        if sparse is None:
            self._client.create_collection(
                collection_name=collection,
                vectors_config=VectorParams(size=vector_dim, distance=Distance.COSINE),
            )
        else:
            self._client.create_collection(
                collection_name=collection,
                vectors_config=VectorParams(size=vector_dim, distance=Distance.COSINE),
                sparse_vectors_config=sparse,
            )
        # On an empty collection the index costs nothing; it grows with the points.
        ensure_text_index(self._client, collection)

    def _ensure_meta_collection(self) -> None:
        if self._meta_collection not in self.collection_names():
            self._unless_made(
                lambda: self._client.create_collection(
                    collection_name=self._meta_collection,
                    vectors_config=VectorParams(size=1, distance=Distance.COSINE),
                )
            )

    @staticmethod
    def _unless_made(create: Callable[[], object]) -> bool:
        """Create a collection; False when another writer (a second job, the manager, the
        search server) made it between the look and the call."""
        try:
            create()
        except UnexpectedResponse as exc:
            if exc.status_code != 409:
                raise
            return False
        return True

    def ensure_collection(
        self, collection: str, vector_dim: int, embedding_model: str, *, hybrid: bool = False
    ) -> None:
        """Create or verify the target collection, meta record, and indexes."""
        if hybrid:
            self.check_hybrid_support()
        self._ensure_meta_collection()

        made = collection not in self.collection_names() and self._unless_made(
            lambda: self._create(collection, vector_dim, hybrid)
        )
        if not made:
            existing_dim = self.collection_dimension(collection)
            if existing_dim != vector_dim:
                raise DimensionMismatchError(
                    f"collection '{collection}' has dimension {existing_dim}, but "
                    f"model '{embedding_model}' produces {vector_dim}; a full run "
                    "with full_scope: collection is the supported way to rebuild "
                    "the collection with a new dimension"
                )
            meta = self.read_meta(collection)
            if meta is not None:
                recorded_model = meta.get("embedding_model")
                if recorded_model and recorded_model != embedding_model:
                    raise ModelMismatchError(
                        f"collection '{collection}' is recorded with embedding model "
                        f"'{recorded_model}', refusing to write with '{embedding_model}'"
                    )
            # Qdrant cannot add a sparse vector to an existing collection (nor drop
            # one), so a change of target.hybrid needs the collection rebuilt.
            if self.has_sparse_vector(collection) != hybrid:
                state = "without" if hybrid else "with"
                raise HybridMismatchError(
                    f"collection '{collection}' exists {state} the sparse vector "
                    f"'{SPARSE_VECTOR_NAME}', but the job sets target.hybrid: "
                    f"{'true' if hybrid else 'false'}; a full run with full_scope: "
                    "collection rebuilds it that way"
                )

        ensure_payload_indexes(self._client, collection)

    def recreate_collection(
        self, collection: str, vector_dim: int, *, hybrid: bool = False
    ) -> None:
        """full_scope=collection: the one supported way to change dimensions
        (and to turn hybrid retrieval on or off)."""
        if hybrid:
            self.check_hybrid_support()
        if collection in self.collection_names():
            self._client.delete_collection(collection_name=collection)
        self._create(collection, vector_dim, hybrid)
        ensure_payload_indexes(self._client, collection)

    # ── meta record ──────────────────────────────────────────────────────────

    def upsert_meta(self, collection: str, embedding_model: str, vector_dim: int) -> None:
        """Write the embedding contract fields of the meta record.

        Fields the ingester does not own, such as ``data_class`` set by the
        side that manages the collection, are carried over unchanged.
        """
        self._ensure_meta_collection()
        point = make_meta_point(collection, embedding_model, vector_dim)
        existing = self.read_meta(collection)
        if existing:
            point.payload = {**existing, **(point.payload or {})}
        self._client.upsert(
            collection_name=self._meta_collection,
            points=[point],
            wait=True,
        )

    def read_meta(self, collection: str) -> dict[str, object] | None:
        """The meta record of ``collection``; None while there is none.

        Read-only: a fresh Qdrant without the meta collection yields None
        instead of creating it, so a dry run leaves nothing behind.
        """
        if self._meta_collection not in self.collection_names():
            return None
        records = self._client.retrieve(
            collection_name=self._meta_collection,
            ids=[meta_point_id(collection)],
            with_payload=True,
        )
        if not records:
            return None
        payload = records[0].payload
        return dict(payload) if payload else None

    def read_meta_if_present(self, collection: str) -> dict[str, object] | None:
        """Like read_meta, but None (and nothing created) on a Qdrant without
        the meta collection."""
        if self._meta_collection not in self.collection_names():
            return None
        return self.read_meta(collection)

    def write_meta_record(self, collection: str, payload: Mapping[str, object]) -> None:
        """Write the meta record of ``collection`` with exactly ``payload``.

        For collections the ingester manages outside a job run (the tuning
        sandboxes), whose record carries fields of their own.
        """
        self._ensure_meta_collection()
        self._client.upsert(
            collection_name=self._meta_collection,
            points=[
                PointStruct(
                    id=meta_point_id(collection),
                    vector=META_VECTOR,
                    payload={**payload, "collection": collection},
                )
            ],
            wait=True,
        )

    def delete_meta_record(self, collection: str) -> None:
        if self._meta_collection not in self.collection_names():
            return
        self._client.delete(
            collection_name=self._meta_collection,
            points_selector=FilterSelector(
                filter=Filter(
                    must=[FieldCondition(key="collection", match=MatchValue(value=collection))]
                )
            ),
            wait=True,
        )

    def meta_records(self) -> list[dict[str, object]]:
        """Every meta record of this Qdrant (one per collection, so few)."""
        if self._meta_collection not in self.collection_names():
            return []
        records: list[dict[str, object]] = []
        offset = None
        while True:
            page, offset = self._client.scroll(
                collection_name=self._meta_collection,
                limit=256,
                offset=offset,
                with_payload=True,
            )
            records.extend(dict(point.payload or {}) for point in page)
            if offset is None:
                return records

    def delete_collection(self, collection: str) -> None:
        if collection in self.collection_names():
            self._client.delete_collection(collection_name=collection)

    def copy_indexes(self, source: str, target: str) -> None:
        """Give ``target`` the payload indexes of ``source`` it does not have yet."""
        present = self.payload_index_fields(target)
        schema = getattr(self._client.get_collection(source), "payload_schema", None) or {}
        for name, info in schema.items():
            if name not in present:
                self._client.create_payload_index(
                    collection_name=target,
                    field_name=name,
                    field_schema=PayloadSchemaType(getattr(info, "data_type", info)),
                    wait=True,
                )

    def copy_points(
        self,
        source: str,
        target: str,
        wanted: Callable[[Mapping[str, Any]], bool],
        batch_size: int = 256,
    ) -> int:
        """Copy the points whose payload is ``wanted``, vectors included."""
        copied = 0
        offset = None
        while True:
            page, offset = self._client.scroll(
                collection_name=source,
                limit=batch_size,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
            points = [
                PointStruct(id=point.id, vector=point.vector, payload=point.payload)  # type: ignore[arg-type]
                for point in page
                if wanted(point.payload or {})
            ]
            self.upsert_points(target, points)
            copied += len(points)
            if offset is None:
                return copied

    # ── writes and deletes ───────────────────────────────────────────────────

    def upsert_points(self, collection: str, points: Sequence[PointStruct]) -> None:
        if points:
            self._client.upsert(collection_name=collection, points=list(points), wait=True)

    def delete_by_source(self, collection: str, job_id: str, source: str) -> None:
        self._client.delete(
            collection_name=collection,
            points_selector=FilterSelector(
                filter=Filter(
                    must=[
                        _job_filter(job_id),
                        FieldCondition(key="source", match=MatchValue(value=source)),
                    ]
                )
            ),
            wait=True,
        )

    def set_access(
        self,
        collection: str,
        job_id: str,
        sources: Sequence[str],
        access: Mapping[str, object],
        managed: Sequence[str],
    ) -> None:
        """Rewrite the access fields of every point of ``sources``.

        Fields in ``access`` are set; fields in ``managed`` that ``access``
        lacks are removed. Vectors and every other payload field stay as they
        are, so a rights change needs no re-embedding.
        """
        if not sources:
            return
        selector = FilterSelector(
            filter=Filter(
                must=[
                    _job_filter(job_id),
                    FieldCondition(key="source", match=MatchAny(any=list(sources))),
                ]
            )
        )
        if access:
            self._client.set_payload(
                collection_name=collection, payload=dict(access), points=selector, wait=True
            )
        stale = [key for key in managed if key not in access]
        if stale:
            self._client.delete_payload(
                collection_name=collection, keys=stale, points=selector, wait=True
            )

    def delete_job_points(self, collection: str, job_id: str) -> None:
        self._client.delete(
            collection_name=collection,
            points_selector=FilterSelector(filter=Filter(must=[_job_filter(job_id)])),
            wait=True,
        )

    def sweep_stale(self, collection: str, run_id: str, job_id: str | None) -> None:
        """The generation sweep: everything this run did not touch.

        scope=job:        ingest_job == job_id AND ingest_run != run_id
        scope=collection: ingest_run != run_id
        """
        stale = FieldCondition(key="ingest_run", match=MatchValue(value=run_id))
        if job_id is not None:
            sweep_filter = Filter(must=_job_filter(job_id), must_not=stale)
        else:
            sweep_filter = Filter(must_not=stale)
        self._client.delete(
            collection_name=collection,
            points_selector=FilterSelector(filter=sweep_filter),
            wait=True,
        )

    def ensure_field_indexes(
        self, collection: str, fields: Mapping[str, PayloadSchemaType]
    ) -> None:
        """Indexes for optional payload fields; idempotent, like the contract ones."""
        for name, schema in fields.items():
            self._client.create_payload_index(
                collection_name=collection, field_name=name, field_schema=schema, wait=True
            )

    def ensure_text_index(self, collection: str) -> bool:
        """The full-text index on the chunk text of an existing collection."""
        return ensure_text_index(self._client, collection)

    # ── reads for probes and reporting ───────────────────────────────────────

    def payload_index_fields(self, collection: str) -> set[str]:
        info = self._client.get_collection(collection)
        schema = getattr(info, "payload_schema", None) or {}
        return set(schema.keys())

    def count_points(self, collection: str, job_id: str | None = None) -> int:
        count_filter = Filter(must=[_job_filter(job_id)]) if job_id else None
        return int(
            self._client.count(
                collection_name=collection, count_filter=count_filter, exact=True
            ).count
        )

    def facet_sources(self, collection: str, job_id: str, limit: int = 10_000) -> set[str]:
        """Distinct payload `source` values of one job, from Qdrant itself.

        Used by append_probe when the state volume was lost — one request
        against the keyword index instead of O(files) lookups.
        """
        result = self._client.facet(
            collection_name=collection,
            key="source",
            facet_filter=Filter(must=[_job_filter(job_id)]),
            limit=limit,
        )
        return {str(hit.value) for hit in result.hits}

    def job_point_counts(self, collections: Iterable[str], job_id: str) -> dict[str, int]:
        return {
            collection: self.count_points(collection, job_id)
            for collection in collections
        }
