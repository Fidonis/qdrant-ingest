"""A writer whose writes to one collection go to another one.

A run that rebuilds a collection addresses it by its name everywhere; the points
land in the staging collection until the switch (see engine.rebuild).
"""

from collections.abc import Mapping, Sequence

from qdrant_client.models import PayloadSchemaType, PointStruct

from store.qdrant_writer import QdrantWriter


class StagedWriter(QdrantWriter):
    def __init__(self, live: QdrantWriter, collection: str, staging: str) -> None:
        super().__init__(live.client, live.meta_collection)
        self._collection = collection
        self.staging = staging

    def _staged(self, collection: str) -> str:
        return self.staging if collection == self._collection else collection

    def upsert_points(self, collection: str, points: Sequence[PointStruct]) -> None:
        super().upsert_points(self._staged(collection), points)

    def delete_by_source(self, collection: str, job_id: str, source: str) -> None:
        super().delete_by_source(self._staged(collection), job_id, source)

    def set_access(
        self,
        collection: str,
        job_id: str,
        sources: Sequence[str],
        access: Mapping[str, object],
        managed: Sequence[str],
    ) -> None:
        super().set_access(self._staged(collection), job_id, sources, access, managed)

    def ensure_field_indexes(
        self, collection: str, fields: Mapping[str, PayloadSchemaType]
    ) -> None:
        super().ensure_field_indexes(self._staged(collection), fields)

    def ensure_text_index(self, collection: str) -> bool:
        return super().ensure_text_index(self._staged(collection))

    def count_points(self, collection: str, job_id: str | None = None) -> int:
        return super().count_points(self._staged(collection), job_id)
