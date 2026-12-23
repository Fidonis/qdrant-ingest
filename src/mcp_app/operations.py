"""The declared operations of the catalog entry ``qdrant.ingest``.

``operations.json`` holds every tool of this server as a platform catalog
declares it (``docs/catalog.md``): name, version, effect, retry class, input
and output schema, highest data class and, for writes and checks, the
resource. ``tools/list`` reports exactly these input schemas, and a call is
checked against its schema before it runs, so what the catalog promises and
what the server accepts are the same. A change of an input schema is a change
of the declaration and needs a new operation ``version``.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from fastmcp.exceptions import ToolError
from fastmcp.tools import FunctionTool, ToolResult
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from mcp.types import ToolAnnotations

DECLARATION = Path(__file__).with_name("operations.json")


@dataclass(frozen=True)
class Operation:
    name: str
    version: int
    effect: str
    retry: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    data_class_max: str
    resource: dict[str, str] | None

    @property
    def annotations(self) -> ToolAnnotations:
        """MCP hints derived from the declared effect and retry class."""
        return ToolAnnotations(
            readOnlyHint=self.effect in ("read", "check"),
            destructiveHint=self.effect == "delete",
            idempotentHint=self.retry in ("safe", "idempotent"),
            openWorldHint=False,
        )


def load_operations(path: Path = DECLARATION) -> dict[str, Operation]:
    data = json.loads(path.read_text(encoding="utf-8"))
    operations: dict[str, Operation] = {}
    for item in data["operations"]:
        operations[item["name"]] = Operation(
            name=item["name"],
            version=item["version"],
            effect=item["effect"],
            retry=item["retry"],
            input_schema=item["input_schema"],
            output_schema=item["output_schema"],
            data_class_max=item["data_class_max"],
            resource=item.get("resource"),
        )
    return operations


OPERATIONS = load_operations()
_VALIDATORS: dict[str, Draft202012Validator] = {}


def _where(path: Any) -> str:
    parts = [str(p) for p in path]
    return ".".join(parts) if parts else "arguments"


class DeclaredTool(FunctionTool):
    """A tool whose input schema is the declared one, enforced before the call.

    Validation messages name the field and the rule only, never the value.
    """

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        schema = self.parameters
        # A model may send null for an optional field it means to leave out;
        # that is read as left out, never passed on as a value.
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        arguments = {
            key: value
            for key, value in arguments.items()
            if not (value is None and key in properties and key not in required)
        }
        cache_key = json.dumps(schema, sort_keys=True)
        validator = _VALIDATORS.get(cache_key)
        if validator is None:
            validator = Draft202012Validator(schema)
            _VALIDATORS[cache_key] = validator
        error = best_match(validator.iter_errors(arguments))
        if error is not None:
            raise ToolError(f"invalid_input: {_where(error.absolute_path)}: {error.validator}")
        return await super().run(arguments)


def declared_tool(fn: Callable[..., Any]) -> DeclaredTool:
    """Wrap ``fn`` as the declared operation of the same name."""
    op = OPERATIONS[fn.__name__]
    tool = cast(
        DeclaredTool,
        DeclaredTool.from_function(
            fn,
            name=op.name,
            annotations=op.annotations,
            output_schema=copy.deepcopy(op.output_schema),
        ),
    )
    tool.parameters = copy.deepcopy(op.input_schema)
    return tool
