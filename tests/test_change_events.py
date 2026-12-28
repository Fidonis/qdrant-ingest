"""Change events: recorded per run into the outbox, signed and retried on delivery."""

import base64
import hashlib
import hmac
import json
import zipfile
from typing import Any

import httpx

from config import Settings
from engine.changes import ChangeRecorder, ChangeTarget, document_id, load_target
from engine.delivery import ChangeDelivery

from conftest import AUTH, ApiHarness, EngineHarness

SECRET = base64.b64encode(b"k" * 32).decode()
TARGET = "http://receiver:8446/links/rag-documents/events"


def _settings(engine: EngineHarness, **overrides: Any) -> Settings:
    values: dict[str, Any] = {"events_target_url": TARGET, "events_secret": SECRET}
    values.update(overrides)
    return engine.settings.model_copy(update=values)


def _enable(engine: EngineHarness, **overrides: Any) -> Settings:
    settings = _settings(engine, **overrides)
    engine.runner.changes = ChangeRecorder(settings, engine.state)
    return settings


def _outbox(engine: EngineHarness) -> list[dict[str, Any]]:
    rows = engine.state.due_changes(now=4e9, limit=1000)
    return [json.loads(row["body"]) for row in rows]


def _doc(name: str) -> str:
    return document_id("job-a", f"local://docs/{name}")


def _types(engine: EngineHarness) -> list[tuple[str, str]]:
    return sorted((event["type"], event["data"]["document_id"]) for event in _outbox(engine))


def _clear(engine: EngineHarness) -> None:
    for row in engine.state.due_changes(now=4e9, limit=1000):
        engine.state.change_delivered(row["event_id"])


# ── recording ────────────────────────────────────────────────────────────────


def test_a_run_that_adds_two_files_emits_two_id_only_events(engine: EngineHarness) -> None:
    _enable(engine)
    engine.write_doc("a.md", "# Secret title\n\nConfidential body text.")
    engine.write_doc("b.md", "# B\n\nBravo.")

    run = engine.runner.run_job(engine.local_job(), "manual_rest")

    events = _outbox(engine)
    assert sorted(event["data"]["document_id"] for event in events) == sorted(
        [_doc("a.md"), _doc("b.md")]
    )
    event = next(e for e in events if e["data"]["document_id"] == _doc("a.md"))
    assert event["specversion"] == "1.0"
    assert event["type"] == "document.added"
    assert event["source"] == "urn:papaia:addon:rag-documents"
    assert event["subject"] == _doc("a.md")
    assert set(event["data"]) == {"job", "collection", "document_id", "content_sha256", "run_id"}
    assert event["data"]["job"] == "job-a"
    assert event["data"]["collection"] == "col-a"
    assert event["data"]["run_id"] == run.run_id
    assert len(event["data"]["content_sha256"]) == 64
    text = json.dumps(events)
    assert "Secret title" not in text and "Confidential" not in text
    assert "a.md" not in text and "docs" not in text
    # The id resolves to the document's first chunk, with the reader's own rights.
    first = engine.qdrant.retrieve("col-a", [event["data"]["document_id"]], with_payload=True)
    assert first[0].payload is not None
    assert first[0].payload["source"] == "local://docs/a.md"


def test_changes_updates_and_removals_are_told_apart(engine: EngineHarness) -> None:
    _enable(engine)
    a = engine.write_doc("a.md", "# A\n\nOne.")
    b = engine.write_doc("b.md", "# B\n\nTwo.")
    for index in range(3):
        engine.write_doc(f"keep{index}.md", f"# K{index}\n\nKeep.")
    job = engine.local_job()
    engine.runner.run_job(job, "manual_rest")
    _clear(engine)

    engine.runner.run_job(job, "manual_rest")
    assert _outbox(engine) == []  # nothing changed

    a.write_text("# A\n\nOne, rewritten.", encoding="utf-8")
    b.unlink()
    engine.runner.run_job(job, "manual_rest")

    assert _types(engine) == [
        *sorted([("document.removed", _doc("b.md")), ("document.updated", _doc("a.md"))]),
    ]


def test_a_touched_file_and_a_full_rerun_of_unchanged_content_emit_nothing(
    engine: EngineHarness,
) -> None:
    import os

    _enable(engine)
    path = engine.write_doc("a.md", "# A\n\nOne.")
    engine.runner.run_job(engine.local_job(), "manual_rest")
    _clear(engine)

    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000_000))
    engine.runner.run_job(engine.local_job(), "manual_rest")
    engine.runner.run_job(engine.local_job(mode="full"), "manual_rest")

    assert _outbox(engine) == []


def test_a_full_run_announces_what_its_sweep_removed(engine: EngineHarness) -> None:
    _enable(engine)
    engine.write_doc("a.md", "# A\n\nOne.")
    gone = engine.write_doc("b.md", "# B\n\nTwo.")
    engine.runner.run_job(engine.local_job(mode="full"), "manual_rest")
    _clear(engine)

    gone.unlink()
    engine.runner.run_job(engine.local_job(mode="full"), "manual_rest")

    assert _types(engine) == [("document.removed", _doc("b.md"))]


def test_dry_runs_and_pending_documents_emit_nothing(engine: EngineHarness) -> None:
    _enable(engine)
    engine.write_doc("a.md", "# A\n\nOne.")

    engine.runner.run_job(engine.local_job(), "manual_rest", dry_run=True)
    engine.runner.run_job(engine.local_job(review="new"), "manual_rest")

    assert _outbox(engine) == []


def test_documents_indexed_before_events_were_on_are_updated_not_added(
    engine: EngineHarness,
) -> None:
    path = engine.write_doc("a.md", "# A\n\nOne.")
    engine.runner.run_job(engine.local_job(), "manual_rest")
    assert _outbox(engine) == []  # off: nothing recorded

    _enable(engine)
    path.write_text("# A\n\nTwo, and longer.", encoding="utf-8")
    engine.runner.run_job(engine.local_job(), "manual_rest")

    assert _types(engine) == [("document.updated", _doc("a.md"))]


def test_settings_that_cannot_be_used_switch_events_off() -> None:
    assert load_target(Settings()) == (None, None)
    for overrides, problem in (
        ({"events_secret": ""}, "not set"),
        ({"events_secret": "not base64!"}, "base64"),
        ({"events_secret": base64.b64encode(b"short").decode()}, "32 bytes"),
        ({"events_target_url": "ftp://x/y"}, "http"),
    ):
        values: dict[str, Any] = {"events_target_url": TARGET, "events_secret": SECRET}
        values.update(overrides)
        target, found = load_target(Settings(**values))
        assert target is None and found is not None and problem in found


# ── delivery ─────────────────────────────────────────────────────────────────


class Receiver:
    def __init__(self, *statuses: int) -> None:
        self.statuses = list(statuses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self.statuses.pop(0) if self.statuses else 202
        return httpx.Response(status)


def _expected(request: httpx.Request, bound: str | None) -> str:
    msg_id = request.headers["webhook-id"]
    stamp = request.headers["webhook-timestamp"]
    if bound is None:
        content = f"{msg_id}.{stamp}.".encode() + request.content
    else:
        content = f"{msg_id}.{stamp}.{bound}\n".encode() + request.content
    mac = hmac.new(b"k" * 32, content, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


def _delivery(
    engine: EngineHarness, receiver: Receiver, clock: list[float], **overrides: Any
) -> ChangeDelivery:
    target = ChangeTarget(_settings(engine, **overrides))
    return ChangeDelivery(
        target,
        engine.state,
        transport=httpx.MockTransport(receiver),
        clock=lambda: clock[0],
    )


def test_events_are_signed_retried_and_removed_once_delivered(engine: EngineHarness) -> None:
    _enable(engine)
    engine.write_doc("a.md", "# A\n\nOne.")
    engine.runner.run_job(engine.local_job(), "manual_rest")
    receiver = Receiver(503)
    clock = [engine.state.due_changes(now=4e9, limit=1)[0]["created_at"] + 1]
    delivery = _delivery(engine, receiver, clock)

    assert delivery.deliver_due() == 1
    assert engine.state.change_outbox_status()["pending"] == 1
    assert delivery.deliver_due() == 0  # waiting for its retry
    clock[0] += 5
    assert delivery.deliver_due() == 1

    assert engine.state.change_outbox_status()["pending"] == 0
    first, second = receiver.requests
    assert str(second.url) == f"{TARGET}/document.added"
    assert second.headers["content-type"] == "application/cloudevents+json"
    assert first.headers["webhook-id"] == second.headers["webhook-id"]
    assert second.headers["webhook-timestamp"] == str(int(clock[0]))
    assert second.headers["webhook-signature"] == _expected(
        second, "rag-documents/document.added"
    )
    assert json.loads(second.content)["id"] == second.headers["webhook-id"]


def test_a_plain_target_gets_the_standard_signature(engine: EngineHarness) -> None:
    plain = "https://hooks.example.com/ingest"
    _enable(engine, events_target_url=plain)
    engine.write_doc("a.md", "# A\n\nOne.")
    engine.runner.run_job(engine.local_job(), "manual_rest")
    receiver = Receiver()

    _delivery(engine, receiver, [4e9], events_target_url=plain).deliver_due()

    (request,) = receiver.requests
    assert str(request.url) == f"{plain}/document.added"
    assert request.headers["webhook-signature"] == _expected(request, None)
    assert json.loads(request.content)["source"] == "urn:qdrant-ingest"


def test_a_refused_event_is_not_retried_and_an_old_one_expires(engine: EngineHarness) -> None:
    _enable(engine)
    engine.write_doc("a.md", "# A\n\nOne.")
    engine.write_doc("b.md", "# B\n\nTwo.")
    engine.runner.run_job(engine.local_job(), "manual_rest")
    created = engine.state.due_changes(now=4e9, limit=10)[0]["created_at"]
    clock = [created + 259_200 + 100]
    receiver = Receiver(400, 503)

    delivery = _delivery(engine, receiver, clock)
    delivery.deliver_due()
    clock[0] += 3600
    delivery.deliver_due()

    status = engine.state.change_outbox_status()
    assert (status["pending"], status["refused"], status["expired"]) == (0, 1, 1)
    assert len(receiver.requests) == 2
    assert {row["last_status"] for row in status["recent_failures"]} == {400, 503}


# ── block list and the outbox view ───────────────────────────────────────────


def test_blocking_a_document_announces_its_removal(api: ApiHarness) -> None:
    settings = _enable(api.env)
    api.engine.changes = ChangeRecorder(settings, api.env.state)
    api.env.write_doc("a.md", "# A\n\nOne.")
    api.write_jobs_yaml(api.default_job())
    api.engine.startup(fire_startup_runs=False)
    api.wait_run(api.engine.trigger_run("job-a", "manual_rest")["run_id"])
    _clear(api.env)

    api.client.post(
        "/v1/jobs/job-a/blocks", headers=AUTH, json={"sources": ["local://docs/a.md"]}
    )

    (event,) = _outbox(api.env)
    assert event["type"] == "document.removed"
    assert event["data"]["run_id"] is None
    view = api.client.get("/v1/outbox", headers=AUTH).json()
    assert view["enabled"] is True and view["pending"] == 1
    assert view["target"] == TARGET


def test_the_outbox_view_reports_a_bad_configuration(api: ApiHarness) -> None:
    api.engine.changes = ChangeRecorder(
        _settings(api.env, events_secret="short"), api.env.state
    )

    view = api.client.get("/v1/outbox", headers=AUTH).json()

    assert view["enabled"] is False
    assert "base64" in view["problem"] or "32 bytes" in view["problem"]


def test_a_rebuild_announces_its_changes_only_once_they_are_searchable(
    engine: EngineHarness,
) -> None:
    _enable(engine)
    engine.write_doc("a.md", "# A\n\nOne.")
    b = engine.write_doc("b.md", "# B\n\nTwo.")
    c = engine.write_doc("c.md", "# C\n\nThree.")
    engine.runner.run_job(engine.local_job(), "manual_rest")
    _clear(engine)

    b.write_text("# B\n\nTwo, rewritten.", encoding="utf-8")
    c.unlink()
    engine.write_doc("d.md", "# D\n\nFour.")
    engine.embeddings.dimension = 4
    rebuild = engine.local_job(
        mode="full", full_scope="collection", embedding={"model": "model-b"}
    )

    before = len(engine.embeddings.texts_embedded)
    engine.embeddings.fail_after_texts = before + 2
    assert engine.runner.run_job(rebuild, "manual_rest").status == "failed"
    assert _outbox(engine) == []  # nothing of it became searchable

    engine.embeddings.fail_after_texts = None
    assert engine.runner.run_job(rebuild, "manual_rest").status == "success"
    assert _types(engine) == sorted(
        [
            ("document.added", _doc("d.md")),
            ("document.removed", _doc("c.md")),
            ("document.updated", _doc("b.md")),
        ]
    )


def test_a_rebuild_announces_no_document_for_an_expanded_archive(engine: EngineHarness) -> None:
    _enable(engine)
    with zipfile.ZipFile(engine.docs_dir / "export.zip", "w") as archive:
        archive.writestr("a.md", "# A\n\nOne.")
    engine.runner.run_job(engine.local_job(expand_archives=True), "manual_rest")
    _clear(engine)

    engine.embeddings.dimension = 4
    rebuild = engine.local_job(
        expand_archives=True,
        mode="full",
        full_scope="collection",
        embedding={"model": "model-b"},
    )
    assert engine.runner.run_job(rebuild, "manual_rest").status == "success"

    assert _types(engine) == []  # the same files with the same content
