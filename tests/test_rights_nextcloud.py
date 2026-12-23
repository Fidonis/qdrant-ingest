"""Document rights derived from Nextcloud group folders and shares."""

import functools
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from catalog.schema import JobConfig, nextcloud_location
from engine import JobRunner
from engine.modes import access_sha
from extract import TikaClient
from rights.model import AclEntry, Grant, GroupFolder, Share, derive_rights
from rights.nextcloud import NextcloudReader, RightsError, derive_job_rights
from sources.rclone import SyncResult

from conftest import AUTH, ApiHarness, EngineHarness
from fakes.nextcloud import FakeNextcloud
from support import TEST_CONNECTION

GROUP_MAP = {"nc-hr": "/hr", "nc-board": "/board", "nc-all": "/staff"}


def _derive(**kwargs: Any) -> Any:
    values: dict[str, Any] = {
        "root": "",
        "folders": [],
        "acl_rules": {},
        "shares": [],
        "group_map": GROUP_MAP,
        "base": Grant(),
    }
    values.update(kwargs)
    return derive_rights(**values)


# ── derivation ───────────────────────────────────────────────────────────────


def test_a_group_folder_grants_its_mapped_groups() -> None:
    rights = _derive(folders=[GroupFolder("Team", {"nc-hr": 31, "nc-board": 1, "nc-x": 0})])
    assert rights.root == Grant()  # outside the folder: the job-wide rights, here nobody
    assert rights.rules == {"Team": Grant((), ("/board", "/hr"))}
    assert rights.grant_for("Team/a/b.pdf") == Grant((), ("/board", "/hr"))
    assert rights.grant_for("Teamwork/a.pdf") == Grant()


def test_an_unmapped_group_makes_the_folder_readable_by_nobody() -> None:
    rights = _derive(folders=[GroupFolder("Team", {"nc-hr": 31, "nc-unknown": 1})])
    assert rights.rules["Team"] == Grant()
    assert rights.unmapped_groups == ["nc-unknown"]
    assert rights.nextcloud_groups == ["nc-hr", "nc-unknown"]
    [warning] = rights.warnings
    assert "nc-unknown" in warning and "readable by nobody" in warning


def test_the_root_may_lie_inside_a_group_folder() -> None:
    rights = _derive(root="Team/HR", folders=[GroupFolder("Team", {"nc-hr": 1})])
    assert rights.root == Grant((), ("/hr",))
    assert rights.rules == {}


def test_outside_group_folders_the_job_wide_rights_apply() -> None:
    rights = _derive(base=Grant(("alice",), ("/staff",)))
    assert rights.root == Grant(("alice",), ("/staff",))


def test_shares_add_persons_and_groups_below_them() -> None:
    rights = _derive(
        folders=[GroupFolder("Team", {"nc-hr": 1})],
        shares=[
            Share("/Team/Board", 1, "nc-board", 1),
            Share("/Team/Board/minutes.pdf", 0, "bob", 17),
            Share("/Team/Board/agenda.pdf", 0, "carol", 0),  # no read bit
            Share("/Team/public", 3, "", 1),
        ],
    )
    assert rights.grant_for("Team/Board/x.pdf") == Grant((), ("/board", "/hr"))
    assert rights.grant_for("Team/Board/minutes.pdf") == Grant(("bob",), ("/board", "/hr"))
    assert rights.grant_for("Team/Board/agenda.pdf") == Grant((), ("/board", "/hr"))
    assert any("public link share" in warning for warning in rights.warnings)


def test_a_group_folder_mounted_inside_another_has_its_own_rights() -> None:
    folders = [
        GroupFolder("Team", {"nc-all": 31}),
        GroupFolder("Team/Board", {"nc-board": 31}),
    ]
    rights = _derive(folders=folders, shares=[Share("/Team", 0, "bob", 1)])
    assert rights.grant_for("Team/a.pdf") == Grant(("bob",), ("/staff",))
    # Neither the outer folder's groups nor a share of it reach into the inner one.
    assert rights.grant_for("Team/Board/minutes.pdf") == Grant((), ("/board",))


def test_advanced_permissions_narrow_and_never_widen() -> None:
    folder = GroupFolder("Team", {"nc-hr": 31, "nc-board": 31, "nc-all": 1}, acl=True)
    rules = {
        # Board: only nc-board, everybody else denied.
        "Team/Board": [
            AclEntry("group", "nc-all", 1, 0),
            AclEntry("group", "nc-hr", 1, 0),
            AclEntry("group", "nc-board", 1, 1),
        ],
        # Personnel: one user denied; only explicitly allowed groups keep reading.
        "Team/Personnel": [AclEntry("user", "dave", 1, 0), AclEntry("group", "nc-hr", 1, 1)],
        # A rule on another bit does not touch reading.
        "Team/Write": [AclEntry("group", "nc-all", 2, 0)],
    }
    rights = _derive(folders=[folder], acl_rules=rules)
    assert rights.grant_for("Team/x.pdf") == Grant((), ("/board", "/hr", "/staff"))
    assert rights.grant_for("Team/Board/x.pdf") == Grant((), ("/board",))
    assert rights.grant_for("Team/Personnel/x.pdf") == Grant((), ("/hr",))
    assert rights.grant_for("Team/Write/x.pdf") == Grant((), ("/board", "/hr", "/staff"))
    assert any("user 'dave'" in warning for warning in rights.warnings)


def test_advanced_permissions_with_no_default_start_from_nobody() -> None:
    folder = GroupFolder("Team", {"nc-hr": 31}, acl=True, acl_default_no_permission=True)
    rights = _derive(
        folders=[folder], acl_rules={"Team/Open": [AclEntry("group", "nc-hr", 1, 1)]}
    )
    assert rights.grant_for("Team/x.pdf") == Grant()
    assert rights.grant_for("Team/Open/x.pdf") == Grant((), ("/hr",))


def test_unreadable_advanced_permissions_close_the_folder() -> None:
    folder = GroupFolder("Team", {"nc-hr": 31}, acl=True, acl_readable=False)
    rights = _derive(folders=[folder])
    assert rights.grant_for("Team/x.pdf") == Grant()
    assert any("readable by nobody" in warning for warning in rights.warnings)


def test_the_payload_has_the_shape_of_static_rules() -> None:
    rights = _derive(folders=[GroupFolder("Team", {"nc-hr": 1})])
    assert rights.access_payload(["tag"], "Team/a.pdf") == {
        "acl_tags": ["tag"],
        "acl_users": [],
        "acl_groups": ["/hr"],
    }
    # Outside every folder: both lists, empty, so nobody reads it.
    assert rights.access_payload([], "loose.pdf") == {"acl_users": [], "acl_groups": []}


# ── schema ───────────────────────────────────────────────────────────────────

URL = "https://cloud.test/remote.php/dav/files/svc"


def _job(**overrides: Any) -> JobConfig:
    source = {
        "type": "webdav",
        "label": "team",
        "url": URL,
        "vendor": "nextcloud",
        "path": "Team",
        "pass": "${env:QI_SECRET_NC}",
        "rights": {"provider": "nextcloud", "group_map": GROUP_MAP},
    }
    source.update(overrides.pop("source", {}))
    job: dict[str, Any] = {
        "id": "team",
        "source": source,
        "target": {"collection": "col-a", "connection": TEST_CONNECTION},
        "mode": "upsert",
        "embedding": {"model": "test-model"},
    }
    job.update(overrides)
    return JobConfig.model_validate(job)


def test_the_location_comes_from_the_url() -> None:
    assert nextcloud_location(URL + "/Gemeinsame%20Dateien", "", "HR/") == (
        "https://cloud.test",
        "svc",
        "Gemeinsame Dateien/HR",
    )
    assert nextcloud_location("https://h/nc/remote.php/webdav/A", "svc", "") == (
        "https://h/nc",
        "svc",
        "A",
    )


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"source": {"vendor": "other"}}, "vendor: nextcloud"),
        ({"source": {"url": "https://cloud.test/dav"}}, "remote.php/dav/files"),
        ({"mode": "append"}, "upsert or full"),
        (
            {
                "target": {
                    "collection": "c",
                    "connection": TEST_CONNECTION,
                    "acl_rules": [{"prefix": "a", "groups": ["/x"]}],
                }
            },
            "exclude each other",
        ),
    ],
)
def test_rights_provider_rules(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _job(**overrides)


# ── reading Nextcloud ────────────────────────────────────────────────────────


def _cloud() -> FakeNextcloud:
    return FakeNextcloud(
        folders=[
            {
                "mount_point": "Team",
                "groups": {"nc-hr": 31, "nc-board": 1},
                "group_details": {
                    "nc-hr": {"displayName": "HR", "permissions": 31, "type": "group"},
                    "nc-board": {"displayName": "Board", "permissions": 1, "type": "group"},
                },
                "acl": False,
            },
            {"mount_point": "Elsewhere", "groups": {"nc-x": 31}, "acl": False},
        ],
        shares=[{"path": "/Team/Board/minutes.md", "share_type": 0, "share_with": "bob",
                 "permissions": 1}],
    )


def test_the_reader_only_reads(tmp_path: Path) -> None:
    cloud = _cloud()
    cloud.folders[0]["acl"] = True
    cloud.acl = {"Team/Board": [("group", "nc-hr", 1, 0), ("group", "nc-board", 1, 1)]}
    rights = derive_job_rights(
        _job(),
        ["policy.md", "Board/minutes.md", "Board/2026/q1.md"],
        environ={"QI_SECRET_NC": "pw"},
        transport=cloud.transport(),
    )
    assert cloud.methods() <= {"GET", "PROPFIND"}
    assert rights.grant_for("policy.md") == Grant((), ("/board", "/hr"))
    assert rights.grant_for("Board/2026/q1.md") == Grant((), ("/board",))
    assert rights.grant_for("Board/minutes.md") == Grant(("bob",), ("/board",))


def test_a_user_id_with_escaped_characters_keeps_every_rule() -> None:
    cloud = _cloud()
    cloud.user = "svc@example.com"
    cloud.folders[0]["acl"] = True
    cloud.acl = {"Team/Board": [("group", "nc-hr", 1, 0), ("group", "nc-board", 1, 1)]}
    rights = derive_job_rights(
        _job(source={"url": "https://cloud.test/remote.php/dav/files/svc%40example.com"}),
        ["Board/x.md"],
        environ={"QI_SECRET_NC": "pw"},
        transport=cloud.transport(),
    )
    assert rights.grant_for("Board/x.md") == Grant((), ("/board",))


def test_a_folder_list_without_groups_is_an_error() -> None:
    cloud = _cloud()
    for folder in cloud.folders:
        folder.pop("groups")
        folder.pop("group_details", None)
    with pytest.raises(RightsError, match="administration rights"):
        derive_job_rights(_job(), ["a.md"], environ={"QI_SECRET_NC": "pw"},
                          transport=cloud.transport())


def test_advanced_permissions_the_user_cannot_manage_close_the_folder() -> None:
    cloud = _cloud()
    cloud.folders[0]["acl"] = True
    cloud.can_manage = False
    rights = derive_job_rights(
        _job(), ["a.md"], environ={"QI_SECRET_NC": "pw"}, transport=cloud.transport()
    )
    assert rights.root == Grant()


def test_reader_reports_http_errors() -> None:
    cloud = _cloud()
    cloud.fail_folders = 403
    reader = NextcloudReader("https://cloud.test", "svc", "pw", transport=cloud.transport())
    with pytest.raises(RightsError, match="403"):
        reader.group_folders()


# ── runs ─────────────────────────────────────────────────────────────────────


def _runner(engine: EngineHarness, tika: TikaClient, cloud: FakeNextcloud) -> JobRunner:
    return JobRunner(
        engine.settings,
        engine.state,
        lambda _connection: engine.writer,
        tika,
        embedder_factory=lambda _model, _data_class: engine.embeddings,
        sync_fn=lambda _job, _settings: SyncResult(
            ok=True, returncode=0, stderr_tail="", duration_seconds=0.0
        ),
        rights_fn=functools.partial(
            derive_job_rights, environ={"QI_SECRET_NC": "pw"}, transport=cloud.transport()
        ),
    )


def _synced(engine: EngineHarness) -> None:
    root = Path(engine.settings.cache_dir) / "team"
    for rel, text in (("policy.md", "# Policy\n\nText."), ("Board/minutes.md", "# M\n\nText.")):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _groups(engine: EngineHarness) -> dict[str, list[str]]:
    return {p["rel_path"]: p["acl_groups"] for p in engine.payloads()}


def test_removing_a_group_removes_its_hits_after_the_next_run(
    engine: EngineHarness, tika_client: TikaClient
) -> None:
    _synced(engine)
    cloud = _cloud()
    runner = _runner(engine, tika_client, cloud)
    first = runner.run_job(_job(), "manual_rest")
    assert first.status == "success", first.error
    assert _groups(engine) == {
        "policy.md": ["/board", "/hr"],
        "Board/minutes.md": ["/board", "/hr"],
    }

    cloud.folders[0]["groups"] = {"nc-hr": 31}
    cloud.folders[0]["group_details"].pop("nc-board")
    second = runner.run_job(_job(), "manual_rest")
    assert second.status == "success", second.error
    assert _groups(engine) == {"policy.md": ["/hr"], "Board/minutes.md": ["/hr"]}
    # Rewritten in place, not re-embedded.
    assert (second.docs_indexed, second.chunks_upserted) == (0, 0)
    rows = {row.rel_path: row.rights_sha for row in engine.state.list_documents("team")}
    assert rows["policy.md"] == access_sha({"acl_users": [], "acl_groups": ["/hr"]})
    stored = engine.state.get_job_rights("team")
    assert stored is not None and stored["run_id"] == second.run_id
    assert stored["nextcloud_groups"] == ["nc-hr"] and stored["unmapped_groups"] == []
    assert stored["folders"] == [{"prefix": "Board/minutes.md", "users": ["bob"],
                                  "groups": ["/hr"]}]


def test_an_unmapped_group_fails_closed_and_is_a_run_warning(
    engine: EngineHarness, tika_client: TikaClient
) -> None:
    _synced(engine)
    cloud = _cloud()
    cloud.folders[0]["group_details"]["nc-new"] = {"permissions": 1, "type": "group"}
    run = _runner(engine, tika_client, cloud).run_job(_job(), "manual_rest")
    assert run.status == "success", run.error
    assert set(map(tuple, _groups(engine).values())) == {()}
    warnings = [e.message for e in engine.state.list_events(run.run_id) if e.level == "warning"]
    assert any("nc-new" in message for message in warnings)


def test_a_failing_provider_fails_the_run_before_writing(
    engine: EngineHarness, tika_client: TikaClient
) -> None:
    _synced(engine)
    cloud = _cloud()
    cloud.fail_folders = 401
    run = _runner(engine, tika_client, cloud).run_job(_job(), "manual_rest")
    assert run.status == "failed"
    assert run.error is not None and run.error.startswith("rights: Nextcloud answered GET")
    assert engine.payloads() == []


def test_rest_rights_of_a_job_without_provider_is_404(api: ApiHarness) -> None:
    api.write_jobs_yaml(api.default_job())
    api.engine.reload_config()
    response = api.client.get("/v1/jobs/job-a/rights", headers=AUTH)
    assert response.status_code == 404
    assert "no rights provider" in response.json()["detail"]
    assert api.client.get("/v1/jobs/nope/rights", headers=AUTH).status_code == 404
