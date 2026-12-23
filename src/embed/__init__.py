"""Embedding client and rate limiting."""

from embed.client import EmbeddingClient, EmbeddingUnavailableError
from embed.data_class import (
    DATA_CLASS_HEADER,
    DATA_CLASSES,
    DEFAULT_DATA_CLASS,
    FAIL_CLOSED_DATA_CLASS,
    resolve_data_class,
)
from embed.limiter import EmbeddingLimiter, LimitedEmbedder

__all__ = [
    "DATA_CLASSES",
    "DATA_CLASS_HEADER",
    "DEFAULT_DATA_CLASS",
    "FAIL_CLOSED_DATA_CLASS",
    "EmbeddingClient",
    "EmbeddingLimiter",
    "EmbeddingUnavailableError",
    "LimitedEmbedder",
    "resolve_data_class",
]
