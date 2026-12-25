"""The switch to a rebuilt collection against a real Qdrant, and how long it takes.

    QDRANT_URL=http://127.0.0.1:6333 uv run python ../tests/functional/rebuild_check.py [points]

Uses collections of its own and removes them afterwards.
"""

import os
import random
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from qdrant_client import QdrantClient  # noqa: E402
from qdrant_client.models import (  # noqa: E402
    Document,
    FieldCondition,
    Filter,
    MatchText,
    PayloadSchemaType,
    PointStruct,
)

from config import Settings  # noqa: E402
from embed.sparse import SPARSE_MODEL, SPARSE_VECTOR_NAME  # noqa: E402
from engine.changes import ChangeRecorder  # noqa: E402
from engine.rebuild import REBUILD_FIELD, Rebuilds, staging_collection  # noqa: E402
from state import StateStore  # noqa: E402
from store import QdrantWriter, point_vector  # noqa: E402

DIMENSION = 1024


def main() -> None:
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 1000
    client = QdrantClient(
        url=os.environ["QDRANT_URL"], api_key=os.environ.get("QDRANT_API_KEY"), timeout=120
    )
    meta = f"meta-{uuid.uuid4().hex}"
    writer = QdrantWriter(client, meta_collection=meta)
    name = f"check-{uuid.uuid4().hex}"
    staging = staging_collection(name)
    rng = random.Random(1)

    def vector() -> list[float]:
        return [rng.uniform(-1, 1) for _ in range(DIMENSION)]

    with tempfile.TemporaryDirectory() as folder:
        state = StateStore(Path(folder) / "state.db")
        changes = ChangeRecorder(Settings(), state)
        try:
            # The searched collection: dense only, another dimension.
            writer.ensure_collection(name, 8, "old-model")
            writer.upsert_meta(name, "old-model", 8)
            writer.recreate_collection(staging, DIMENSION, hybrid=True)
            writer.ensure_field_indexes(staging, {"document_date": PayloadSchemaType.DATETIME})
            writer.write_meta_record(
                staging,
                {
                    "embedding_model": "new-model",
                    "vector_dimension": DIMENSION,
                    REBUILD_FIELD: {"target": name, "job": "j", "run": "r", "ready": True},
                },
            )
            first = vector()
            for start in range(0, total, 256):
                points = []
                for index in range(start, min(start + 256, total)):
                    text = f"Wartung der Anlage Nummer {index}"
                    points.append(
                        PointStruct(
                            id=str(uuid.uuid5(uuid.NAMESPACE_OID, str(index))),
                            vector=point_vector(
                                first if index == 0 else vector(), text, hybrid=True
                            ),
                            payload={"text": text, "source": f"s{index}", "ingest_job": "j"},
                        )
                    )
                writer.upsert_points(staging, points)
            state.block_document("j", "s1", None, None)

            started = time.monotonic()
            Rebuilds(state, lambda: changes).settle_all(writer, lambda _job: None)
            seconds = time.monotonic() - started

            assert writer.count_points(name) == total - 1, "all but the blocked document"
            assert writer.collection_dimension(name) == DIMENSION
            assert writer.has_sparse_vector(name)
            assert "document_date" in writer.payload_index_fields(name)
            record = writer.read_meta(name)
            assert record is not None and record["embedding_model"] == "new-model"
            assert staging not in writer.collection_names()
            assert writer.read_meta(staging) is None
            dense = client.query_points(name, query=first, limit=1).points[0]
            assert dense.payload is not None and dense.payload["source"] == "s0"
            assert dense.score > 0.999, dense.score
            sparse = client.query_points(
                name,
                query=Document(text="Nummer 7", model=SPARSE_MODEL),
                using=SPARSE_VECTOR_NAME,
                limit=1,
            ).points[0]
            assert sparse.payload is not None and sparse.payload["source"] == "s7"
            words = Filter(must=[FieldCondition(key="text", match=MatchText(text="nummer 9"))])
            assert client.count(name, count_filter=words).count == 1
        finally:
            state.close()
            for each in (name, staging, meta):
                client.delete_collection(each)
    print(f"rebuild switch: ok, {total} points of {DIMENSION} dimensions in {seconds:.1f} s")


if __name__ == "__main__":
    main()
