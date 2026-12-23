"""SharePoint and OneDrive sources through Microsoft Graph, against a fake Graph."""

import functools
import shutil
from collections.abc import Iterator
from typing import Any

import jwt
import pytest
from pydantic import ValidationError

from catalog.schema import JobConfig
from sources.graph import client_assertion, load_certificate
from sources.graph_rights import map_rights, parse_permissions
from sources.native import SourceError, encode_segment, manifest_path, sync_native

from conftest import EngineHarness
from fakes.graph import DOWNLOAD, LOGIN, FakeGraph, make_certificate
from support import make_job

CERT_ENV = "QI_SECRET_GRAPH_CERT"
TEAM_GROUP = "6f1c2a1e-0000-4000-8000-000000000001"


@pytest.fixture(scope="module")
def certificate() -> tuple[str, Any]:
    return make_certificate()


@pytest.fixture
def graph() -> FakeGraph:
    fake = FakeGraph()
    fake.add_folder("f-projects", "Projects")
    fake.add_folder("f-archive", "Archive")
    fake.add_file("i-a", "Plan.docx", b"plan v1", parent="f-projects")
    fake.add_file("i-b", "Budget.pdf", b"budget v1", parent="f-projects")
    fake.add_file("i-c", "Old.pdf", b"old", parent="f-archive")
    return fake


def _source(**overrides: Any) -> dict[str, Any]:
    source: dict[str, Any] = {
        "type": "sharepoint",
        "label": "team-docs",
        "tenant_id": "tenant-1",
        "client_id": "app-1",
        "certificate": "${env:" + CERT_ENV + "}",
        "site": "contoso.sharepoint.com:/sites/Team",
        "library": "Documents",
    }
    source.update(overrides)
    if source["type"] == "onedrive":
        source.pop("site", None)
        source.pop("library", None)
    return source


def _job(**overrides: Any) -> JobConfig:
    source_overrides = overrides.pop("source", {})
    kwargs: dict[str, Any] = {
        "id": "sp",
        "source": _source(**source_overrides),
        "embedding": {"model": "test-model"},
    }
    kwargs.update(overrides)
    return JobConfig.model_validate(make_job(**kwargs))


@pytest.fixture
def wired(
    engine: EngineHarness, graph: FakeGraph, certificate: tuple[str, Any]
) -> Iterator[EngineHarness]:
    pem, _key = certificate
    engine.runner._sync = functools.partial(  # type: ignore[method-assign]
        _sync, environ={CERT_ENV: pem}, transport=graph.transport()
    )
    engine.tika.set_response("Plan.docx", [{"X-TIKA:content": "the plan", "dc:title": "Plan"}])
    engine.tika.set_response("Budget.pdf", [{"X-TIKA:content": "the budget"}])
    engine.tika.set_response("Old.pdf", [{"X-TIKA:content": "old things"}])
    yield engine


def _sync(job: JobConfig, settings: Any, *, environ: dict[str, str], transport: Any) -> Any:
    return sync_native(job, settings, environ, transport=transport, sleep=lambda _s: None)


def _by_item(engine: EngineHarness) -> dict[str, dict[str, Any]]:
    return {
        payload["item_name"]: payload
        for payload in engine.payloads()
        if payload["chunk_index"] == 0 and "!" not in payload["rel_path"]
    }


# ── schema ───────────────────────────────────────────────────────────────────


def test_a_sharepoint_source_needs_a_site_or_a_drive() -> None:
    with pytest.raises(ValidationError, match="site or drive_id"):
        _job(source={"site": "", "library": ""})
    with pytest.raises(ValidationError, match="drive_id excludes"):
        _job(source={"drive_id": "b!x"})
    assert _job(source={"site": "", "library": "", "drive_id": "b!x"}).source.type == "sharepoint"


def test_onedrive_source_validates() -> None:
    job = _job(source={"type": "onedrive", "user": "alice@contoso.com"})
    assert job.source.type == "onedrive"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"source": {"rclone_flags": ["--fast-list"]}}, "rclone sources only"),
        ({"source": {"graph_url": "http://graph.local"}}, "https only"),
        ({"source": {"certificate": "-----BEGIN"}}, "literal credential"),
        (
            {"target": {"collection": "c", "acl_rules": [{"prefix": "x", "groups": ["/g"]}]}},
            "acl_rules do not apply",
        ),
        (
            {"target": {"collection": "c", "extra_payload": {"web_url": "x"}}},
            "may not override fields",
        ),
        (
            {"source": {"rights": {"provider": "graph"}},
             "target": {"collection": "c", "acl_groups": ["/g"]}},
            "exclude each other",
        ),
        ({"source": {"rights": {"provider": "graph"}}, "mode": "append"}, "upsert or full"),
    ],
)
def test_invalid_graph_jobs_are_rejected(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _job(**overrides)


# ── authentication ───────────────────────────────────────────────────────────


def test_the_client_assertion_is_signed_with_the_certificate(
    certificate: tuple[str, Any],
) -> None:
    pem, key = certificate
    loaded, thumbprint = load_certificate(pem)
    token_url = f"{LOGIN}/tenant-1/oauth2/v2.0/token"
    assertion = client_assertion(loaded, thumbprint, "app-1", token_url, 1_800_000_000)
    header = jwt.get_unverified_header(assertion)
    assert header["alg"] == "RS256"
    assert header["x5t"] == thumbprint
    claims = jwt.decode(
        assertion,
        key.public_key(),
        algorithms=["RS256"],
        audience=token_url,
        options={"verify_exp": False, "verify_nbf": False, "verify_iat": False},
    )
    assert claims["iss"] == claims["sub"] == "app-1"


def test_a_certificate_without_a_key_is_refused() -> None:
    with pytest.raises(SourceError, match="private key and the certificate"):
        load_certificate("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")


# ── sync and runs ────────────────────────────────────────────────────────────


def test_a_library_is_indexed_with_stable_ids_and_real_names(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    job = _job()
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert run.docs_indexed == 3

    payloads = _by_item(wired)
    assert set(payloads) == {"Plan.docx", "Budget.pdf", "Old.pdf"}
    plan = payloads["Plan.docx"]
    assert plan["source"] == "sharepoint://team-docs/i-a.docx"
    assert plan["item_path"] == "Projects/Plan.docx"
    assert plan["web_url"].endswith("/Plan.docx")
    # A document without its own title takes the real file name, not the id.
    assert payloads["Budget.pdf"]["title"] == "Budget"

    # Strictly read-only: GET to Graph and the download host, POST only for the token.
    methods = {(method, url.split("/")[2]) for method, url in graph.requests}
    assert methods == {
        ("POST", "login.microsoftonline.com"),
        ("GET", "graph.microsoft.com"),
        ("GET", DOWNLOAD.split("/")[2]),
    }
    form = graph.token_forms[0]
    assert form["grant_type"] == ["client_credentials"]
    assert form["scope"] == ["https://graph.microsoft.com/.default"]
    assert "client_secret" not in form


def test_a_rename_and_move_is_not_re_embedded(wired: EngineHarness, graph: FakeGraph) -> None:
    job = _job()
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    embedded = len(wired.embeddings.texts_embedded)
    downloads = len(graph.downloads)

    graph.change(
        "i-b",
        name="Budget 2027.pdf",
        parentReference={"id": "f-archive"},
        lastModifiedDateTime="2026-12-02T08:00:00Z",
        webUrl="https://contoso.sharepoint.com/sites/Team/Documents/Archive/Budget 2027.pdf",
    )
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert len(wired.embeddings.texts_embedded) == embedded
    assert len(graph.downloads) == downloads
    assert run.docs_indexed == 0 and run.docs_deleted == 0

    payloads = _by_item(wired)
    assert "Budget.pdf" not in payloads
    moved = payloads["Budget 2027.pdf"]
    assert moved["source"] == "sharepoint://team-docs/i-b.pdf"
    assert moved["item_path"] == "Archive/Budget 2027.pdf"
    assert moved["web_url"].endswith("/Archive/Budget 2027.pdf")


def test_a_renamed_folder_updates_the_paths_below_it(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    job = _job()
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    graph.change("f-projects", name="Projects 2026")
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    assert _by_item(wired)["Plan.docx"]["item_path"] == "Projects 2026/Plan.docx"


def test_changed_content_is_downloaded_and_embedded_again(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    job = _job()
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    graph.content["i-a"] = b"plan v2, longer"
    wired.tika.set_response("Plan.docx", [{"X-TIKA:content": "the new plan"}])
    graph.change("i-a", cTag="c2", size=15, lastModifiedDateTime="2026-12-03T08:00:00Z")
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert run.docs_indexed == 1
    assert graph.downloads.count("i-a") == 2
    assert "the new plan" in [p["text"] for p in wired.payloads()]


def test_a_deleted_file_is_deleted_from_the_index(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    job = _job(safety={"max_delete_ratio": 1.0})
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    graph.delete("i-c")
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert run.docs_deleted == 1
    assert "Old.pdf" not in _by_item(wired)


def test_an_expired_delta_link_reads_the_drive_in_full(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    job = _job(safety={"max_delete_ratio": 1.0})
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    # Gone while the link expired: the full listing simply no longer has it.
    graph.items.pop("i-c")
    graph.expire_next_delta = True
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert run.docs_deleted == 1
    assert len(graph.downloads) == 3  # nothing unchanged was downloaded again


def test_folder_and_filters_apply_to_the_real_paths(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    job = _job(source={"folder": "Projects"}, filters={"include": ["**/*.pdf"]})
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert set(_by_item(wired)) == {"Budget.pdf"}


def test_throttling_is_retried(wired: EngineHarness, graph: FakeGraph) -> None:
    graph.throttle_next = 2
    assert wired.runner.run_job(_job(), "manual_rest").status == "success"


def test_an_unreadable_source_fails_the_run_without_secrets(
    wired: EngineHarness, certificate: tuple[str, Any]
) -> None:
    job = _job(source={"library": "Missing"})
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "failed"
    assert "no document library 'Missing'" in (run.sync_stderr_tail or "")
    assert "PRIVATE KEY" not in (run.sync_stderr_tail or "")


def test_an_empty_cache_is_read_again_in_full(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    job = _job()
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    shutil.rmtree(wired.settings.cache_dir)
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert len(graph.downloads) == 6
    assert manifest_path(wired.settings, job).is_file()


def test_ids_with_separators_are_encoded() -> None:
    assert encode_segment("b!abc/def") == "b%21abc%2Fdef"
    assert encode_segment("..") == "%2E%2E"
    assert encode_segment("01ABC_x-y.z") == "01ABC_x-y.z"


# ── rights ───────────────────────────────────────────────────────────────────


def _grant(**identity: Any) -> dict[str, Any]:
    return {"roles": ["read"], "grantedToV2": identity}


def test_permissions_become_persons_and_groups() -> None:
    raw = parse_permissions(
        [
            _grant(user={"displayName": "Alice", "email": "Alice@Contoso.com"}),
            _grant(group={"id": TEAM_GROUP.upper(), "displayName": "Team"}),
            _grant(siteGroup={"id": "3", "displayName": "Team Members"}),
            _grant(siteUser={"loginName": "c:0o.c|federateddirectoryclaimprovider|" + TEAM_GROUP}),
            _grant(siteUser={"loginName": "c:0(.s|true", "displayName": "Everyone"}),
            _grant(user={"displayName": "Guest without address"}),
            {"roles": ["read"], "link": {"scope": "organization", "type": "view"}},
            {
                "roles": ["read"],
                "link": {"scope": "users", "type": "view"},
                "grantedToIdentitiesV2": [{"user": {"email": "bob@contoso.com"}}],
            },
            {"roles": [], "grantedToV2": {"user": {"email": "nobody@contoso.com"}}},
        ]
    ).as_dict()
    assert raw["users"] == ["alice@contoso.com", "bob@contoso.com"]
    assert raw["groups"] == [TEAM_GROUP, "sharepoint:Team Members"]
    assert any("Everyone" in note for note in raw["notes"])
    assert any("organization sharing link" in note for note in raw["notes"])
    assert any("no e-mail address" in note for note in raw["notes"])


def test_an_unmapped_group_makes_the_document_readable_by_nobody() -> None:
    raw = {"users": ["alice@contoso.com"], "groups": [TEAM_GROUP, "sharepoint:Visitors"]}
    mapped = map_rights({"a": raw, "b": {"users": [], "groups": [TEAM_GROUP]}, "c": None},
                        {TEAM_GROUP.upper(): "/team"})
    assert mapped.access["a"] == {"acl_users": [], "acl_groups": []}
    assert mapped.access["b"] == {"acl_users": [], "acl_groups": ["/team"]}
    assert mapped.access["c"] == {"acl_users": [], "acl_groups": []}
    assert mapped.unmapped_groups == ["sharepoint:Visitors"]
    assert any("sharepoint:Visitors" in warning for warning in mapped.warnings)


def test_item_permissions_feed_the_access_fields_and_follow_changes(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    graph.permissions["i-a"] = [_grant(group={"id": TEAM_GROUP}),
                                _grant(user={"email": "alice@contoso.com"})]
    graph.permissions["i-b"] = [_grant(siteGroup={"displayName": "Team Owners"})]
    graph.permissions["i-c"] = [_grant(siteGroup={"displayName": "Unknown"})]
    job = _job(
        source={
            "rights": {
                "provider": "graph",
                "group_map": {TEAM_GROUP: "/team", "sharepoint:Team Owners": "/owners"},
            }
        },
        target={"collection": "col-a", "acl_tags": ["m365"]},
    )
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert all("deltashowsharingchanges" not in prefer for prefer in graph.prefer)
    payloads = _by_item(wired)
    assert payloads["Plan.docx"]["acl_groups"] == ["/team"]
    assert payloads["Plan.docx"]["acl_users"] == ["alice@contoso.com"]
    assert payloads["Plan.docx"]["acl_tags"] == ["m365"]
    assert payloads["Budget.pdf"]["acl_groups"] == ["/owners"]
    assert payloads["Old.pdf"]["acl_groups"] == [] and payloads["Old.pdf"]["acl_users"] == []
    events = [event.message for event in wired.state.list_events(run.run_id)]
    assert any("sharepoint:Unknown" in message for message in events)

    # A changed item has its permissions read again; the change is rewritten in place.
    embedded = len(wired.embeddings.texts_embedded)
    graph.permissions["i-b"] = [_grant(user={"email": "carol@contoso.com"})]
    graph.change("i-b", lastModifiedDateTime="2026-12-04T08:00:00Z")
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert len(wired.embeddings.texts_embedded) == embedded
    budget = _by_item(wired)["Budget.pdf"]
    assert budget["acl_users"] == ["carol@contoso.com"]
    assert budget["acl_groups"] == []


def test_sharing_changes_on_a_folder_reach_the_files_below_it(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    graph.permissions["i-a"] = [_grant(group={"id": TEAM_GROUP})]
    rights = {"provider": "graph", "group_map": {TEAM_GROUP: "/team"},
              "track_sharing_changes": True}
    job = _job(source={"rights": rights})
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    assert any("deltashowsharingchanges" in prefer for prefer in graph.prefer)
    assert _by_item(wired)["Plan.docx"]["acl_groups"] == ["/team"]

    # Only the folder is reported; the file below it inherits the change.
    graph.permissions["i-a"] = [_grant(user={"email": "dave@contoso.com"})]
    graph.change("f-projects", **{"@microsoft.graph.sharedChanged": "True"})
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    plan = _by_item(wired)["Plan.docx"]
    assert plan["acl_users"] == ["dave@contoso.com"] and plan["acl_groups"] == []


def test_a_moved_folder_has_the_permissions_below_it_read_again(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    graph.permissions["i-a"] = [_grant(group={"id": TEAM_GROUP})]
    job = _job(source={"rights": {"provider": "graph", "group_map": {TEAM_GROUP: "/team"}}})
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    assert _by_item(wired)["Plan.docx"]["acl_groups"] == ["/team"]

    # Only the moved folder is reported; what lies below it inherits from the new parent.
    graph.permissions["i-a"] = [_grant(user={"email": "dave@contoso.com"})]
    graph.change("f-projects", parentReference={"id": "f-archive"})
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    plan = _by_item(wired)["Plan.docx"]
    assert plan["acl_users"] == ["dave@contoso.com"] and plan["acl_groups"] == []


def test_rights_switched_on_again_are_not_taken_from_before(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    graph.permissions["i-a"] = [_grant(group={"id": TEAM_GROUP})]
    rights = {"provider": "graph", "group_map": {TEAM_GROUP: "/team"}}
    assert wired.runner.run_job(_job(source={"rights": rights}), "manual_rest").status == "success"

    # The change is reported while the job derives no rights, and only then.
    graph.permissions["i-a"] = [_grant(user={"email": "dave@contoso.com"})]
    graph.change("i-a")
    assert wired.runner.run_job(_job(), "manual_rest").status == "success"

    run = wired.runner.run_job(_job(source={"rights": rights}), "manual_rest")
    assert run.status == "success", run.error
    plan = _by_item(wired)["Plan.docx"]
    assert plan["acl_users"] == ["dave@contoso.com"] and plan["acl_groups"] == []


# ── tuning ───────────────────────────────────────────────────────────────────


def _tuning(engine: EngineHarness, job: JobConfig) -> Any:
    from engine.tuning import TuningService

    return TuningService(
        engine.settings,
        engine.tika_client,
        lambda _model, _data_class: engine.embeddings,
        lambda _name: engine.writer,
        lambda: {job.target.connection},
    )


def test_a_preview_reads_the_cached_files_under_their_real_names(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    job = _job()
    assert wired.runner.run_job(job, "manual_rest").status == "success"

    body = _tuning(wired, job).preview(job, files=[], sample=10, chunking=None, max_chunks=10)

    texts = {chunk["text"] for entry in body["files"] for chunk in entry["chunks"]}
    assert {"the plan", "the budget", "old things"} <= texts
    assert all(entry["status"] == "ok" for entry in body["files"])


def test_a_sandbox_of_a_graph_job_carries_the_item_fields_and_fails_closed(
    wired: EngineHarness, graph: FakeGraph
) -> None:
    import time

    job = _job(source={"rights": {"provider": "graph", "group_map": {}}})
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    tuning = _tuning(wired, job)

    record = tuning.create_sandbox(job, files=[], sample=10, chunking=None, ttl_seconds=600)
    deadline = time.monotonic() + 10
    while record["status"] == "building" and time.monotonic() < deadline:
        time.sleep(0.02)
        record = tuning.get_sandbox(record["id"])

    assert record["status"] == "ready", record
    assert record["rights"] == "none"
    points = [
        payload
        for payload in wired.qdrant.payloads(record["collection"])
        if "item_name" in payload
    ]
    assert {payload["item_name"] for payload in points} == {"Plan.docx", "Budget.pdf", "Old.pdf"}
    assert all(payload["acl_users"] == [] and payload["acl_groups"] == [] for payload in points)
