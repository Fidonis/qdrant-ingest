"""The full-text index against a real Qdrant: whole words, phrases, idempotence.

    QDRANT_URL=http://127.0.0.1:6333 uv run python ../tests/functional/text_index_check.py

Uses a collection of its own and removes it afterwards.
"""

import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from qdrant_client import QdrantClient  # noqa: E402
from qdrant_client.models import (  # noqa: E402
    FieldCondition,
    Filter,
    MatchPhrase,
    MatchText,
    PointStruct,
)

from store import QdrantWriter  # noqa: E402

TEXTS = [
    "Der Prüfbericht AB-4711 liegt der Wartung bei",
    "Wartung der Anlage, Bericht folgt",
    "Bericht der Wartung",
]


def main() -> None:
    client = QdrantClient(url=os.environ["QDRANT_URL"], api_key=os.environ.get("QDRANT_API_KEY"))
    writer = QdrantWriter(client, meta_collection=f"meta-{uuid.uuid4().hex}")
    name = f"check-{uuid.uuid4().hex}"

    def found(match: MatchText | MatchPhrase) -> set[object]:
        condition = Filter(must=[FieldCondition(key="text", match=match)])
        return {p.id for p in client.scroll(name, scroll_filter=condition, limit=10)[0]}

    try:
        writer.recreate_collection(name, 2)
        client.upsert(
            name,
            [PointStruct(id=i, vector=[1.0, 0.0], payload={"text": t})
             for i, t in enumerate(TEXTS)],
            wait=True,
        )  # fmt: skip
        assert found(MatchText(text="bericht wartung")) == {1, 2}, "whole words, any order"
        assert found(MatchPhrase(phrase="bericht der wartung")) == {2}, "the exact phrase"
        assert found(MatchPhrase(phrase="ab-4711")) == {0}, "a number with a hyphen"
        assert found(MatchText(text="prüfbericht")) == {0}, "umlauts, any case"
        assert writer.ensure_text_index(name) is False, "an existing index stays"
    finally:
        client.delete_collection(name)
    print("full-text index: ok")


if __name__ == "__main__":
    main()
