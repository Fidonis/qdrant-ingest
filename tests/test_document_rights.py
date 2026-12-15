"""Per-document rights: acl_users, acl_groups and acl_rules on the target."""

import os
from typing import Any

import pytest
from pydantic import ValidationError
from qdrant_client.models import FieldCondition, Filter, FilterSelector, MatchValue

from catalog.schema import JobConfig, TargetConfig
from engine.modes import access_sha
from store import QdrantWriter

from conftest import EngineHarness
from fakes.qdrant import FakeQdrant
from support import TEST_CONNECTION, make_job


def _target(**fields: Any) -> TargetConfig:
    return TargetConfig.model_validate(
        {"collection": "col-a", "connection": TEST_CONNECTION, **fields}
    )


def _by_source(engine: EngineHarness) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for payload in engine.payloads():
        grouped.setdefault(payload["source"], []).append(payload)
    return grouped


def _rights(payload: dict[str, Any]) -> tuple[Any, Any, Any]:
    return payload.get("acl_tags"), payload.get("acl_users"), payload.get("acl_groups")


# ── schema ───────────────────────────────────────────────────────────────────


def test_a_target_without_persons_or_groups_writes_only_its_tags() -> None:
    assert _target().access_payload("a.md") == {}
    assert _target(acl_tags=["b", "a"]).access_payload("a.md") == {"acl_tags": ["b", "a"]}
    assert not _target(acl_tags=["x"]).has_rights


def test_job_wide_rights_are_sorted_and_deduplicated() -> None:
    target = _target(acl_users=["bob", "alice", "bob"], acl_groups=["/team"])
    assert target.access_payload("any/where.md") == {
        "acl_users": ["alice", "bob"],
        "acl_groups": ["/team"],
    }


def test_rights_with_only_groups_still_write_an_empty_user_list() -> None:
    # An empty list is explicit: the point names nobody personally.
    assert _target(acl_groups=["/team"]).access_payload("a.md") == {
        "acl_users": [],
        "acl_groups": ["/team"],
    }


def test_the_longest_matching_rule_replaces_the_job_wide_rights() -> None:
    target = _target(
        acl_tags=["nc"],
        acl_groups=["/team"],
        acl_rules=[
            {"prefix": "10_GF", "groups": ["/gf"]},
            {"prefix": "10_GF/Personal", "users": ["sebastian"]},
            {"prefix": "/20_HR/", "groups": []},
        ],
    )
    assert target.access_payload("00_Firma/a.md")["acl_groups"] == ["/team"]
    assert target.access_payload("10_GF/b.md")["acl_groups"] == ["/gf"]
    narrow = target.access_payload("10_GF/Personal/c.md")
    assert narrow == {"acl_tags": ["nc"], "acl_users": ["sebastian"], "acl_groups": []}
    # A rule naming nobody makes its folder invisible to everyone.
    assert target.access_payload("20_HR/d.md") == {
        "acl_tags": ["nc"],
        "acl_users": [],
        "acl_groups": [],
    }


def test_a_rule_matches_whole_path_segments_only() -> None:
    target = _target(acl_groups=["/team"], acl_rules=[{"prefix": "10_GF", "groups": ["/gf"]}])
    assert target.access_payload("10_GF")["acl_groups"] == ["/gf"]
    assert target.access_payload("10_GF_old/a.md")["acl_groups"] == ["/team"]
    assert target.access_payload("x/10_GF/a.md")["acl_groups"] == ["/team"]


def test_a_rule_matches_an_umlaut_in_either_unicode_form() -> None:
    composed, decomposed = "Geschäftsführung", "Gescha\u0308ftsfu\u0308hrung"
    for prefix, folder in [(composed, decomposed), (decomposed, composed)]:
        target = _target(acl_groups=["/team"], acl_rules=[{"prefix": prefix, "groups": ["/gf"]}])
        assert target.access_payload(f"{folder}/a.md")["acl_groups"] == ["/gf"]


def test_names_are_stripped_and_blank_ones_refused() -> None:
    target = _target(acl_users=[" alice "], acl_rules=[{"prefix": "a", "groups": ["/gf "]}])
    assert target.access_payload("b.md")["acl_users"] == ["alice"]
    assert target.access_payload("a/b.md")["acl_groups"] == ["/gf"]
    for fields in ({"acl_users": [" "]}, {"acl_groups": [""]},
                   {"acl_rules": [{"prefix": "a", "users": [""]}]}):
        with pytest.raises(ValidationError):
            _target(**fields)


@pytest.mark.parametrize("prefix", ["", "/", "a//b", "a/../b", "./a", "a/."])
def test_malformed_rule_prefixes_are_rejected(prefix: str) -> None:
    with pytest.raises(ValidationError, match="prefix"):
        _target(acl_rules=[{"prefix": prefix, "groups": ["/x"]}])


def test_a_prefix_named_twice_is_rejected() -> None:
    with pytest.raises(ValidationError, match="twice"):
        _target(acl_rules=[{"prefix": "a", "users": ["x"]}, {"prefix": "/a/", "users": ["y"]}])


def test_unknown_rule_keys_are_rejected() -> None:
    with pytest.raises(ValidationError):
        _target(acl_rules=[{"prefix": "a", "roles": ["x"]}])


@pytest.mark.parametrize("key", ["acl_users", "acl_groups"])
def test_extra_payload_cannot_shadow_the_rights_fields(key: str) -> None:
    with pytest.raises(ValidationError, match=key):
        JobConfig.model_validate(
            make_job(target={"collection": "col-a", "extra_payload": {key: ["x"]}})
        )


def test_access_sha_ignores_nothing_but_absence() -> None:
    assert access_sha({}) is None
    one = access_sha({"acl_users": ["a"], "acl_groups": []})
    assert one == access_sha({"acl_groups": [], "acl_users": ["a"]})
    assert one != access_sha({"acl_users": ["a"], "acl_groups": ["/g"]})
    assert one != access_sha({"acl_users": ["a"]})


# ── indexing ─────────────────────────────────────────────────────────────────


def _rights_job(engine: EngineHarness, **target: Any) -> JobConfig:
    return engine.local_job(
        mode="upsert",
        target={"collection": "col-a", "acl_tags": ["team:qa"], **target},
    )


def test_indexing_writes_the_rights_of_each_file(engine: EngineHarness) -> None:
    engine.write_doc("open/a.md", "# A\n\nAlpha.")
    engine.write_doc("gf/b.md", "# B\n\nBravo.")
    job = _rights_job(
        engine,
        acl_groups=["/team"],
        acl_rules=[{"prefix": "gf", "groups": ["/gf"], "users": ["sebastian"]}],
    )
    run = engine.runner.run_job(job, "manual_rest")

    assert run.status == "success"
    points = _by_source(engine)
    for payload in points["local://docs/open/a.md"]:
        assert _rights(payload) == (["team:qa"], [], ["/team"])
    for payload in points["local://docs/gf/b.md"]:
        assert _rights(payload) == (["team:qa"], ["sebastian"], ["/gf"])
    row = engine.state.get_document("job-a", "local://docs/gf/b.md")
    assert row is not None
    assert row.rights_sha == access_sha(job.target.access_payload("gf/b.md"))


def test_a_job_without_rights_writes_no_rights_fields(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\nAlpha.")
    engine.runner.run_job(engine.local_job(mode="upsert"), "manual_rest")

    for payload in engine.payloads():
        assert payload["acl_tags"] == ["team:qa"]
        assert "acl_users" not in payload and "acl_groups" not in payload


def test_embedded_documents_carry_the_rights_of_their_container(
    engine: EngineHarness,
) -> None:
    engine.tika.set_response(
        "mail.eml",
        [
            {"X-TIKA:content": "outer body " * 20, "Content-Type": "message/rfc822"},
            {"X-TIKA:content": "inner text " * 20, "resourceName": "/offer.docx"},
        ],
    )
    (engine.docs_dir / "gf").mkdir()
    (engine.docs_dir / "gf" / "mail.eml").write_bytes(b"From: a@example.org\n\nbody")
    job = engine.local_job(
        mode="upsert",
        expand_embedded=True,
        target={"collection": "col-a", "acl_rules": [{"prefix": "gf", "groups": ["/gf"]}]},
    )
    engine.runner.run_job(job, "manual_rest")

    points = _by_source(engine)
    assert set(points) == {"local://docs/gf/mail.eml", "local://docs/gf/mail.eml!offer.docx"}
    for payloads in points.values():
        for payload in payloads:
            assert payload["acl_groups"] == ["/gf"]

    # Narrowing the folder reaches the attachment too, without re-embedding.
    embedded_before = len(engine.embeddings.texts_embedded)
    narrowed = engine.local_job(
        mode="upsert",
        expand_embedded=True,
        target={"collection": "col-a", "acl_rules": [{"prefix": "gf", "users": ["sebastian"]}]},
    )
    run = engine.runner.run_job(narrowed, "manual_rest")

    assert run.status == "success"
    assert len(engine.embeddings.texts_embedded) == embedded_before
    for payload in engine.payloads():
        assert payload["acl_users"] == ["sebastian"]
        assert payload["acl_groups"] == []
    child = engine.state.get_document("job-a", "local://docs/gf/mail.eml!offer.docx")
    assert child is not None
    assert child.rights_sha == access_sha(narrowed.target.access_payload("gf/mail.eml"))


# ── reconciliation of unchanged documents ────────────────────────────────────


def test_a_rights_change_rewrites_unchanged_documents_without_reembedding(
    engine: EngineHarness,
) -> None:
    engine.write_doc("a.md", "# A\n\n" + " ".join(f"w{i}" for i in range(600)))
    engine.write_doc("b.md", "# B\n\nBravo.")
    engine.runner.run_job(_rights_job(engine, acl_groups=["/team"]), "manual_rest")
    stored = engine.qdrant.collections["col-a"]["points"]
    points_before = {pid: dict(rec["payload"]) for pid, rec in stored.items()}
    assert len(points_before) > 2  # a.md spans several chunks
    embedded_before = len(engine.embeddings.texts_embedded)

    changed = _rights_job(
        engine, acl_groups=["/team"], acl_rules=[{"prefix": "a.md", "users": ["alice"]}]
    )
    run = engine.runner.run_job(changed, "manual_rest")

    assert run.status == "success"
    assert run.docs_unchanged == 2 and run.docs_indexed == 0
    assert len(engine.embeddings.texts_embedded) == embedded_before
    after = engine.qdrant.collections["col-a"]["points"]
    assert set(after) == set(points_before)  # same point ids, nothing re-created
    for pid, record in after.items():
        payload = record["payload"]
        if payload["source"] == "local://docs/a.md":
            assert _rights(payload) == (["team:qa"], ["alice"], [])
        else:
            assert _rights(payload) == (["team:qa"], [], ["/team"])
        # Same text, same run tag: the points were not rewritten.
        untouched = {k: v for k, v in payload.items() if k not in ("acl_users", "acl_groups")}
        before = {
            k: v for k, v in points_before[pid].items() if k not in ("acl_users", "acl_groups")
        }
        assert untouched == before
    messages = [event.message for event in engine.state.list_events(run.run_id)]
    assert any("access fields of 1 indexed documents" in m for m in messages)


def test_a_second_run_with_the_same_rights_writes_nothing(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\nAlpha.")
    job = _rights_job(engine, acl_users=["alice"])
    engine.runner.run_job(job, "manual_rest")
    calls_before = engine.qdrant.set_payload_calls

    run = engine.runner.run_job(job, "manual_rest")

    assert engine.qdrant.set_payload_calls == calls_before
    messages = [event.message for event in engine.state.list_events(run.run_id)]
    assert not any("access fields" in m for m in messages)


def test_removing_all_rights_removes_the_fields(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\nAlpha.")
    engine.runner.run_job(_rights_job(engine, acl_users=["alice"]), "manual_rest")
    embedded_before = len(engine.embeddings.texts_embedded)

    run = engine.runner.run_job(_rights_job(engine), "manual_rest")

    assert run.status == "success"
    assert len(engine.embeddings.texts_embedded) == embedded_before
    for payload in engine.payloads():
        assert payload["acl_tags"] == ["team:qa"]
        assert "acl_users" not in payload and "acl_groups" not in payload


def test_a_tag_change_alone_is_applied_too(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\nAlpha.")
    engine.runner.run_job(_rights_job(engine), "manual_rest")
    embedded_before = len(engine.embeddings.texts_embedded)

    retagged = engine.local_job(
        mode="upsert", target={"collection": "col-a", "acl_tags": ["team:other"]}
    )
    engine.runner.run_job(retagged, "manual_rest")

    assert len(engine.embeddings.texts_embedded) == embedded_before
    assert [p["acl_tags"] for p in engine.payloads()] == [["team:other"]]


def test_a_touched_file_gets_its_new_rights(engine: EngineHarness) -> None:
    # Stage 2: new mtime, same bytes.
    path = engine.write_doc("a.md", "# A\n\nAlpha.")
    engine.runner.run_job(_rights_job(engine, acl_users=["alice"]), "manual_rest")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    embedded_before = len(engine.embeddings.texts_embedded)

    engine.runner.run_job(_rights_job(engine, acl_users=["bob"]), "manual_rest")

    assert len(engine.embeddings.texts_embedded) == embedded_before
    assert [p["acl_users"] for p in engine.payloads()] == [["bob"]]


def test_dry_run_counts_rights_updates_without_writing(engine: EngineHarness) -> None:
    engine.write_doc("a.md", "# A\n\nAlpha.")
    engine.runner.run_job(_rights_job(engine, acl_users=["alice"]), "manual_rest")
    calls_before = engine.qdrant.set_payload_calls

    changed = _rights_job(engine, acl_users=["bob"])
    run = engine.runner.run_job(changed, "manual_rest", dry_run=True)

    assert engine.qdrant.set_payload_calls == calls_before
    assert [p["acl_users"] for p in engine.payloads()] == [["alice"]]
    row = engine.state.get_document("job-a", "local://docs/a.md")
    assert row is not None
    alice = _rights_job(engine, acl_users=["alice"])
    assert row.rights_sha == access_sha(alice.target.access_payload("a.md"))
    messages = [event.message for event in engine.state.list_events(run.run_id)]
    assert any("would update the access fields of 1 indexed documents" in m for m in messages)

    # The real run afterwards still applies the change.
    engine.runner.run_job(changed, "manual_rest")
    assert [p["acl_users"] for p in engine.payloads()] == [["bob"]]


def test_rows_from_before_the_upgrade_get_their_rights_once(engine: EngineHarness) -> None:
    # State rows written by 1.1 have no rights_sha; the first run fills it.
    engine.write_doc("a.md", "# A\n\nAlpha.")
    job = _rights_job(engine, acl_groups=["/team"])
    engine.runner.run_job(job, "manual_rest")
    row = engine.state.get_document("job-a", "local://docs/a.md")
    assert row is not None
    row.rights_sha = None
    engine.state.upsert_document(row)
    for record in engine.qdrant.collections["col-a"]["points"].values():
        record["payload"].pop("acl_groups")
        record["payload"].pop("acl_users")

    engine.runner.run_job(job, "manual_rest")
    calls = engine.qdrant.set_payload_calls
    engine.runner.run_job(job, "manual_rest")

    assert [p["acl_groups"] for p in engine.payloads()] == [["/team"]]
    assert engine.qdrant.set_payload_calls == calls


@pytest.mark.parametrize("same_run", [True, False])
def test_withdrawn_rights_reach_the_points_of_a_version_that_no_longer_extracts(
    engine: EngineHarness, same_run: bool
) -> None:
    # The last good version stays searchable when a new one fails. Its rights must
    # follow jobs.yaml, whether they change in the failing run or in a later one.
    content = {"X-TIKA:content": "x" * 200, "xmpTPg:NPages": "1"}
    engine.tika.set_response("x.pdf", [{**content, "Content-Type": "application/pdf"}])
    path = engine.docs_dir / "x.pdf"
    path.write_bytes(b"%PDF-good")
    wide, narrow = (_rights_job(engine, acl_users=[name]) for name in ("alice", "bob"))
    engine.runner.run_job(wide, "manual_rest")
    assert [p["acl_users"] for p in engine.payloads()] == [["alice"]]

    path.write_bytes(b"%PDF-broken now")
    engine.tika.status_queue = [422]
    engine.runner.run_job(narrow if same_run else wide, "manual_rest")
    row = engine.state.get_document("job-a", "local://docs/x.pdf")
    assert row is not None and row.status == "failed_extract"
    if not same_run:
        engine.runner.run_job(narrow, "manual_rest")

    assert [p["acl_users"] for p in engine.payloads()] == [["bob"]]
    calls = engine.qdrant.set_payload_calls
    engine.runner.run_job(narrow, "manual_rest")
    assert engine.qdrant.set_payload_calls == calls  # written once


def test_withdrawn_rights_reach_a_file_that_grew_too_large(engine: EngineHarness) -> None:
    path = engine.write_doc("a.md", "# A\n\nAlpha.")
    engine.runner.run_job(_rights_job(engine, acl_users=["alice"]), "manual_rest")
    path.write_text("# A\n\n" + "Alpha. " * 200, encoding="utf-8")
    narrow = engine.local_job(
        mode="upsert",
        filters={"max_file_bytes": 100},
        target={"collection": "col-a", "acl_users": ["bob"]},
    )
    engine.runner.run_job(narrow, "manual_rest")

    row = engine.state.get_document("job-a", "local://docs/a.md")
    assert row is not None and row.status == "skipped_too_large"
    assert [p["acl_users"] for p in engine.payloads()] == [["bob"]]


def test_a_rule_without_any_file_is_reported(engine: EngineHarness) -> None:
    engine.write_doc("management/a.md", "# A\n\nAlpha.")
    job = _rights_job(
        engine,
        acl_groups=["/team"],
        acl_rules=[{"prefix": "Management", "groups": ["/gf"]}, {"prefix": "management"}],
    )
    run = engine.runner.run_job(job, "manual_rest")

    warnings = [e.message for e in engine.state.list_events(run.run_id) if e.level == "warning"]
    assert [m for m in warnings if "acl_rules" in m and "'Management'" in m]
    assert not [m for m in warnings if "'management'" in m]


# ── writer ───────────────────────────────────────────────────────────────────


def test_set_access_touches_only_the_named_sources_of_the_job() -> None:
    qdrant = FakeQdrant()
    qdrant.collections["c"] = {"dim": 2, "points": {}, "indexes": set()}
    store = qdrant.collections["c"]["points"]
    for pid, job, source in [("1", "j", "s1"), ("2", "j", "s2"), ("3", "k", "s1")]:
        store[pid] = {
            "vector": [0.0, 1.0],
            "payload": {"ingest_job": job, "source": source, "acl_users": ["old"],
                        "acl_groups": ["/old"], "text": pid},
        }
    writer = QdrantWriter(qdrant, "_meta")  # type: ignore[arg-type]

    writer.set_access("c", "j", ["s1"], {"acl_users": ["new"]}, ("acl_users", "acl_groups"))

    assert store["1"]["payload"] == {"ingest_job": "j", "source": "s1",
                                     "acl_users": ["new"], "text": "1"}
    assert store["2"]["payload"]["acl_users"] == ["old"]
    assert store["3"]["payload"]["acl_users"] == ["old"]
    assert store["3"]["payload"]["acl_groups"] == ["/old"]


def test_set_access_with_no_sources_sends_nothing() -> None:
    qdrant = FakeQdrant()
    writer = QdrantWriter(qdrant, "_meta")  # type: ignore[arg-type]
    writer.set_access("c", "j", [], {"acl_users": ["x"]}, ("acl_users",))
    assert qdrant.set_payload_calls == 0


def test_the_selector_is_scoped_by_job_and_source() -> None:
    # Guards the filter shape the real server receives.
    captured: list[Any] = []

    class Recorder:
        def set_payload(self, **kwargs: Any) -> None:
            captured.append(kwargs["points"])

        def delete_payload(self, **kwargs: Any) -> None:
            captured.append(kwargs["points"])

    QdrantWriter(Recorder(), "_meta").set_access(  # type: ignore[arg-type]
        "c", "j", ["s1"], {"acl_users": []}, ("acl_users", "acl_groups")
    )
    assert len(captured) == 2
    for selector in captured:
        assert isinstance(selector, FilterSelector)
        assert isinstance(selector.filter, Filter)
        must = selector.filter.must
        assert isinstance(must, list)
        assert FieldCondition(key="ingest_job", match=MatchValue(value="j")) in must
        assert any(getattr(c, "key", None) == "source" for c in must)
