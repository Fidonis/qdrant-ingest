"""The data class of a collection, declared on every embedding request.

The class is part of the `_collection_meta` record of the target collection
(field ``data_class``), written by the side that manages the collection. The
ingester only reads it and passes it on as the ``x-papaia-data-class`` header,
so the gateway in front of the embeddings endpoint can refuse a model that is
not cleared for the data. A job cannot override it.
"""

from collections.abc import Mapping

DATA_CLASS_HEADER = "x-papaia-data-class"
DATA_CLASS_FIELD = "data_class"

# Ascending sensitivity; the order is shared with the consuming side.
DATA_CLASSES: tuple[str, ...] = (
    "public",
    "internal",
    "partner_contact",
    "personal",
    "employee",
    "confidential",
    "special",
    "professional_secret",
)

# A collection written before data classes existed carries no field.
DEFAULT_DATA_CLASS = "internal"
# A value this version does not know is treated as the most sensitive class.
FAIL_CLOSED_DATA_CLASS = DATA_CLASSES[-1]


def resolve_data_class(meta: Mapping[str, object] | None) -> str:
    """The class a collection's meta record declares.

    No record or no field means ``internal``; any value outside the scale
    (wrong case, empty, not a string) means ``professional_secret``.
    """
    if meta is None:
        return DEFAULT_DATA_CLASS
    value = meta.get(DATA_CLASS_FIELD)
    if value is None:
        return DEFAULT_DATA_CLASS
    if isinstance(value, str) and value in DATA_CLASSES:
        return value
    return FAIL_CLOSED_DATA_CLASS
