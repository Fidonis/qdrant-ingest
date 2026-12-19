"""The standard operations describe_access and check_access, the declared
operations, and the gate for a token a module obtained by token exchange."""

import json
import re
import time
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import Any

import jwt
import pytest
import yaml
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP

from api.rest import create_app as create_rest_app
from mcp_app import OIDCValidator, build_mcp_app
from mcp_app.operations import DECLARATION, OPERATIONS
from mcp_app.tools import register_tools

from conftest import ApiHarness
from fakes.oidc import AUDIENCE, ISSUER, OPERATOR_ROLE, FakeIssuer

CATALOG_DOC = Path(__file__).resolve().parent.parent / "docs" / "catalog.md"
TOOLS_12 = {
    "list_ingest_jobs",
    "get_ingest_job",
    "trigger_reindex",
    "get_ingest_status",
    "list_ingest_runs",
    "get_ingest_run",
    "list_ingest_collections",
    "reload_ingest_config",
}
STANDARD = {"describe_access", "check_access"}
SECRET = "confidential-value"


def _payload(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None):
        return dict(result.structured_content)
    return dict(json.loads(result.content[0].text))


def _server(api: ApiHarness, roles: Collection[str] | None) -> FastMCP:
    mcp: FastMCP = FastMCP("test")
    register_tools(mcp, api.engine, OPERATOR_ROLE, roles=lambda: roles)
    return mcp


@pytest.fixture
def two_jobs(api: ApiHarness) -> ApiHarness:
    docs = str(api.env.docs_dir)
    api.write_jobs_yaml(
        api.default_job(),
        api.default_job(
            id="job-b",
            source={"type": "local", "label": "docs-b", "path": docs},
            target={"collection": "col-b"},
        ),
        api.default_job(
            id="job-off",
            enabled=False,
            source={"type": "local", "label": "docs-off", "path": docs},
            target={"collection": "col-off"},
        ),
    )
    api.engine.startup(fire_startup_runs=False)
    return api


# ── the declaration ───────────────────────────────────────────────────────────


def test_declaration_names_every_tool_once() -> None:
    data = json.loads(DECLARATION.read_text(encoding="utf-8"))
    assert data["entry"] == "qdrant.ingest"
    assert data["audience"] == "mcp-qdrant-ingest"
    names = [op["name"] for op in data["operations"]]
    assert len(names) == len(set(names)) == 10
    assert set(names) == TOOLS_12 | STANDARD


def test_writes_and_checks_name_their_resource() -> None:
    for name, operation in OPERATIONS.items():
        if operation.effect in ("write", "delete", "check"):
            assert operation.resource is not None, name
            assert operation.resource["id_field"] in operation.input_schema["properties"], name
        else:
            assert operation.resource is None, name
    assert OPERATIONS["trigger_reindex"].effect == "write"
    assert OPERATIONS["trigger_reindex"].resource == {"type": "job", "id_field": "job_id"}
    assert OPERATIONS["reload_ingest_config"].effect == "read"
    assert OPERATIONS["describe_access"].effect == "read"
    assert OPERATIONS["check_access"].effect == "check"
    assert not any(op.effect == "delete" for op in OPERATIONS.values())


async def test_tools_list_reports_the_declared_operations(api: ApiHarness) -> None:
    async with Client(_server(api, {OPERATOR_ROLE})) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert sorted(tools) == sorted(OPERATIONS)
    for name, operation in OPERATIONS.items():
        tool = tools[name]
        assert tool.inputSchema == operation.input_schema, name
        assert tool.outputSchema == {"type": "object"}, name
        hints = tool.annotations
        assert hints is not None
        assert hints.readOnlyHint is (operation.effect in ("read", "check")), name
        assert hints.destructiveHint is False, name
        assert hints.idempotentHint is (operation.retry in ("safe", "idempotent")), name


def _documented_entry() -> dict[str, Any]:
    text = CATALOG_DOC.read_text(encoding="utf-8")
    match = re.search(r"<!-- entry -->\s*```yaml\n(.*?)```", text, re.DOTALL)
    assert match, "docs/catalog.md has no entry block"
    entries = yaml.safe_load(match.group(1))["exposes"]
    assert len(entries) == 1
    return dict(entries[0])


def test_documented_entry_matches_the_declaration() -> None:
    entry = _documented_entry()
    declared = json.loads(DECLARATION.read_text(encoding="utf-8"))
    assert entry["id"] == declared["entry"]
    assert entry["audience"] == declared["audience"]
    assert entry["kind"] == "mcp"
    assert entry["identity"] == ["person"]
    assert entry["standard_operations"] == ["describe_access", "check_access"]
    keys = ("name", "version", "effect", "retry", "input_schema", "output_schema",
            "data_class_max", "resource")
    documented = [{k: op[k] for k in keys if k in op} for op in entry["operations"]]
    assert documented == [{k: op[k] for k in keys if k in op} for op in declared["operations"]]
    for op in entry["operations"]:
        assert op["via"] == "tools"
        assert op["rights_check"] == "server"
        assert set(op["title"]) == {"de", "en"}


def test_documented_events_are_ids_only() -> None:
    events = _documented_entry()["events"]
    assert [e["name"] for e in events] == [
        "document.added", "document.updated", "document.removed"
    ]
    for event in events:
        assert event["version"] == 1
        assert event["data_class_max"] == "internal"
        data = event["payload_schema"]
        assert data["additionalProperties"] is False
        assert set(data["properties"]) == {
            "job", "collection", "document_id", "content_sha256", "run_id"
        }


# ── describe_access ───────────────────────────────────────────────────────────


async def test_describe_access_names_jobs_and_collections(two_jobs: ApiHarness) -> None:
    async with Client(_server(two_jobs, {OPERATOR_ROLE, "other"})) as client:
        answer = _payload(await client.call_tool("describe_access", {}))
    assert set(answer) == {"scopes", "as_of"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", answer["as_of"])
    assert answer["scopes"] == [
        {
            "resource_type": "job",
            "ids_or_pattern": ["job-a", "job-b", "job-off"],
            "rights": ["read", "write"],
        },
        # A disabled job's collection is not one the ingester lists.
        {"resource_type": "collection", "ids_or_pattern": ["col-a", "col-b"], "rights": ["read"]},
    ]


async def test_describe_access_without_the_role_holds_nothing(two_jobs: ApiHarness) -> None:
    for roles in ({"someone-else"}, None):
        async with Client(_server(two_jobs, roles)) as client:
            answer = _payload(await client.call_tool("describe_access", {}))
        assert answer["scopes"] == []


async def test_in_process_call_without_a_token_fails_closed(
    two_jobs: ApiHarness, mcp_server: FastMCP
) -> None:
    async with Client(mcp_server) as client:
        answer = _payload(await client.call_tool("describe_access", {}))
        check = _payload(await client.call_tool(
            "check_access", {"resources": [{"type": "job", "id": "job-a"}], "right": "read"}
        ))
    assert answer["scopes"] == []
    assert check["results"] == [{"type": "job", "id": "job-a", "allowed": False}]


async def test_empty_operator_role_admits_every_valid_token(two_jobs: ApiHarness) -> None:
    mcp: FastMCP = FastMCP("test")
    register_tools(mcp, two_jobs.engine, "", roles=lambda: set())
    async with Client(mcp) as client:
        answer = _payload(await client.call_tool("describe_access", {}))
    assert [scope["resource_type"] for scope in answer["scopes"]] == ["job", "collection"]


async def test_describe_access_without_jobs_is_empty(api: ApiHarness) -> None:
    api.write_jobs_yaml()
    api.engine.startup(fire_startup_runs=False)
    async with Client(_server(api, {OPERATOR_ROLE})) as client:
        answer = _payload(await client.call_tool("describe_access", {}))
    assert answer["scopes"] == []


# ── check_access ──────────────────────────────────────────────────────────────


async def test_check_access_answers_in_the_asked_order(two_jobs: ApiHarness) -> None:
    asked = [
        {"type": "job", "id": "job-b"},
        {"type": "job", "id": "nope"},
        {"type": "collection", "id": "col-a"},
        {"type": "collection", "id": "col-off"},
        {"type": "job", "id": "job-a"},
    ]
    async with Client(_server(two_jobs, {OPERATOR_ROLE})) as client:
        read = _payload(await client.call_tool(
            "check_access", {"resources": asked, "right": "read"}
        ))
        write = _payload(await client.call_tool(
            "check_access", {"resources": asked, "right": "write"}
        ))
        delete = _payload(await client.call_tool(
            "check_access", {"resources": asked, "right": "delete"}
        ))
    assert set(read) == {"results"}
    assert [r["allowed"] for r in read["results"]] == [True, False, True, False, True]
    assert [r["allowed"] for r in write["results"]] == [True, False, False, False, True]
    assert [r["allowed"] for r in delete["results"]] == [False] * 5
    assert [(r["type"], r["id"]) for r in read["results"]] == [
        (a["type"], a["id"]) for a in asked
    ]
    assert all(set(r) == {"type", "id", "allowed"} for r in read["results"])


async def test_check_access_without_the_role_allows_nothing(two_jobs: ApiHarness) -> None:
    async with Client(_server(two_jobs, {"someone-else"})) as client:
        answer = _payload(await client.call_tool(
            "check_access", {"resources": [{"type": "job", "id": "job-a"}], "right": "read"}
        ))
    assert answer["results"] == [{"type": "job", "id": "job-a", "allowed": False}]


async def test_standard_operations_have_no_side_effects(two_jobs: ApiHarness) -> None:
    async with Client(_server(two_jobs, {OPERATOR_ROLE})) as client:
        await client.call_tool("describe_access", {})
        await client.call_tool(
            "check_access", {"resources": [{"type": "job", "id": "job-a"}], "right": "write"}
        )
    assert two_jobs.env.state.list_runs() == []


@pytest.mark.parametrize(
    ("name", "arguments", "refusal"),
    [
        ("describe_access", {"job_id": SECRET}, "arguments: additionalProperties"),
        ("check_access", {"resources": [], "right": "read"}, "resources: minItems"),
        ("check_access", {"resources": [{"type": "job", "id": "j"}] * 101, "right": "read"},
         "resources: maxItems"),
        ("check_access", {"resources": [{"type": "run", "id": "r"}], "right": "read"},
         "resources.0.type: enum"),
        ("check_access", {"resources": [{"type": "job", "id": ""}], "right": "read"},
         "resources.0.id: minLength"),
        ("check_access", {"resources": [{"type": "job", "id": "j"}], "right": SECRET},
         "right: enum"),
        ("get_ingest_job", {}, "arguments: required"),
        ("get_ingest_job", {"job_id": SECRET * 10}, "job_id: maxLength"),
        ("trigger_reindex", {"job_id": "job-a", "mode": SECRET}, "mode: enum"),
        ("list_ingest_runs", {"limit": "10"}, "limit: type"),
        ("list_ingest_jobs", {"unknown": SECRET}, "arguments: additionalProperties"),
    ],
)
async def test_invalid_input_is_refused_without_the_value(
    two_jobs: ApiHarness, name: str, arguments: dict[str, Any], refusal: str
) -> None:
    async with Client(_server(two_jobs, {OPERATOR_ROLE})) as client:
        result = await client.call_tool(name, arguments, raise_on_error=False)
    assert result.is_error
    text = result.content[0].text  # type: ignore[union-attr]
    assert text == f"invalid_input: {refusal}"
    assert SECRET not in text
    assert two_jobs.env.state.list_runs() == []


async def test_null_for_an_optional_field_is_left_out(two_jobs: ApiHarness) -> None:
    async with Client(_server(two_jobs, {OPERATOR_ROLE})) as client:
        runs = _payload(await client.call_tool(
            "list_ingest_runs", {"job_id": None, "limit": None}
        ))
        status = _payload(await client.call_tool("get_ingest_status", {"job_id": None}))
    assert runs["count"] == 0
    assert len(status["jobs"]) == 3


# ── the gate: a token obtained by token exchange ──────────────────────────────

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1.0"},
    },
}
MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def _exchanged_token(issuer: FakeIssuer, **claims: Any) -> str:
    """A token as token exchange issues it: a module's client as `azp`, only the
    server's audience, the person's roles."""
    now = int(time.time())
    body: dict[str, Any] = {
        "sub": "person-1",
        "azp": "papaia-work",
        "aud": AUDIENCE,
        "iss": ISSUER,
        "iat": now,
        "exp": now + 300,
        "realm_access": {"roles": [OPERATOR_ROLE]},
    }
    body.update(claims)
    return jwt.encode(body, issuer.private_pem, algorithm="RS256", headers={"kid": issuer.kid})


@pytest.fixture
def gated(two_jobs: ApiHarness) -> Iterator[tuple[TestClient, FakeIssuer]]:
    issuer = FakeIssuer()
    validator = OIDCValidator(ISSUER, AUDIENCE, transport=issuer.transport())
    mcp_app = build_mcp_app(two_jobs.engine, validator, OPERATOR_ROLE, path="/mcp")
    app = create_rest_app(two_jobs.settings, two_jobs.engine, two_jobs.metrics, mcp_app)
    with TestClient(app) as client:
        yield client, issuer


def _rpc_result(body: str) -> dict[str, Any]:
    """The JSON-RPC message of a reply, sent as JSON or as one SSE event."""
    if body.lstrip().startswith("{"):
        return dict(json.loads(body))
    data = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
    return dict(json.loads(data[-1]))


def _call(client: TestClient, token: str, name: str, arguments: dict[str, Any]) -> Any:
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    init = client.post("/mcp", headers=headers, json=INITIALIZE)
    if init.status_code != 200:
        return init
    session = init.headers.get("mcp-session-id")
    if session:
        headers["mcp-session-id"] = session
    client.post(
        "/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    reply = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert reply.status_code == 200
    return _rpc_result(reply.text)["result"]["structuredContent"]


def test_exchanged_token_is_accepted_and_its_roles_apply(
    gated: tuple[TestClient, FakeIssuer],
) -> None:
    client, issuer = gated
    answer = _call(client, _exchanged_token(issuer), "describe_access", {})
    assert [scope["resource_type"] for scope in answer["scopes"]] == ["job", "collection"]
    check = _call(
        client,
        _exchanged_token(issuer, aud=[AUDIENCE]),
        "check_access",
        {"resources": [{"type": "job", "id": "job-a"}], "right": "write"},
    )
    assert check["results"] == [{"type": "job", "id": "job-a", "allowed": True}]


def test_exchanged_token_with_a_client_role_is_accepted(
    gated: tuple[TestClient, FakeIssuer],
) -> None:
    client, issuer = gated
    token = _exchanged_token(
        issuer,
        realm_access={"roles": []},
        resource_access={"mcp-qdrant-ingest": {"roles": [OPERATOR_ROLE]}},
    )
    answer = _call(client, token, "describe_access", {})
    assert answer["scopes"]


def test_exchanged_token_without_the_role_is_refused(
    gated: tuple[TestClient, FakeIssuer],
) -> None:
    client, issuer = gated
    token = _exchanged_token(issuer, realm_access={"roles": ["papaia-user"]})
    reply = _call(client, token, "describe_access", {})
    assert reply.status_code == 403
    assert reply.json()["error"] == "missing_operator_role"


def test_token_for_another_audience_is_refused(
    gated: tuple[TestClient, FakeIssuer],
) -> None:
    client, issuer = gated
    reply = _call(client, _exchanged_token(issuer, aud="papaia-work"), "describe_access", {})
    assert reply.status_code == 401
