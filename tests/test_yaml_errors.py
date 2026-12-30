"""A syntax error is reported by its line and column."""

from pathlib import Path

import pytest

from catalog import load_catalog
from catalog.secret_store import SecretStore
from config import Settings
from connections.loader import load_connections

BROKEN = [
    'api_key: "example-value\nx: 1\n',
    "api_key: example-value: x\n",
    "api_key: *example-value\n",
    "api_key: !example-value x\n",
    'api_key: "\\qexample-value"\n',
    "api_key: example-value\x01\n",
]


@pytest.mark.parametrize("text", BROKEN)
def test_every_loader_names_the_place_only(tmp_path: Path, text: str) -> None:
    path = tmp_path / "file.yaml"
    path.write_text(text, encoding="utf-8")

    messages = [
        load_catalog(path, Settings()).config_error,
        load_connections(path, Settings(), {}).error_summary,
        SecretStore(path, "key").problem(),
    ]

    for message in messages:
        assert message is not None and "invalid YAML" in message
        assert "example-value" not in message


def test_the_place_is_named(tmp_path: Path) -> None:
    path = tmp_path / "connections.yaml"
    path.write_text("version: 1\nconnections:\n  - api_key: a: b\n", encoding="utf-8")

    [issue] = load_connections(path, Settings(), {}).errors

    assert issue.message == "invalid YAML at line 3, column 15"
