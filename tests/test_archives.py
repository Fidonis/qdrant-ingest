"""expand_archives: the files of a ZIP archive as documents of their own."""

import io
import stat
import struct
import zipfile
from pathlib import Path

import pytest

from engine.modes import archive_params, job_params_sha
from extract.archive import (
    ArchiveError,
    ArchiveLimits,
    ArchiveMember,
    _check_directory,
    read_members,
)

from conftest import AUTH, ApiHarness, EngineHarness

LIMITS = ArchiveLimits(
    max_entries=20, max_total_bytes=1_000_000, max_ratio=100, max_member_bytes=500_000
)
SOURCE = "local://docs/export.zip"


def write_zip(path: Path, members: dict[str, str | bytes], **kwargs: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return path


def members_of(path: Path, tmp_path: Path, limits: ArchiveLimits = LIMITS) -> list[ArchiveMember]:
    return list(read_members(path, tmp_path / "work", limits))


# ── reading an archive ───────────────────────────────────────────────────────


def test_a_member_is_on_disk_only_while_it_is_current(tmp_path: Path) -> None:
    path = write_zip(tmp_path / "a.zip", {"x/one.md": "# One", "two.txt": "two"})
    seen = []
    for member in read_members(path, tmp_path / "work", LIMITS):
        assert member.path is not None
        assert list((tmp_path / "work").iterdir()) == [member.path]
        seen.append((member.name, member.path.read_text(), member.path.suffix))
    assert seen == [("x/one.md", "# One", ".md"), ("two.txt", "two", ".txt")]
    assert not (tmp_path / "work").exists()


@pytest.mark.parametrize(
    "name",
    ["../evil.md", "a/../../evil.md", "/etc/evil.md", "C:/evil.md", "..\\evil.md", "a//b.md",
     "a\x07b.md", "x" * 600 + ".md"],
)  # fmt: skip
def test_a_name_that_is_no_plain_path_is_left_out(name: str, tmp_path: Path) -> None:
    path = write_zip(tmp_path / "in" / "a.zip", {name: "evil", "good.md": "good"})
    members = members_of(path, tmp_path)
    assert [m.name for m in members if m.reason is None] == ["good.md"]
    assert not list(tmp_path.rglob("evil*"))


def test_links_and_operating_system_files_are_left_out(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as archive:
        link = zipfile.ZipInfo("link.md")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "/etc/passwd")
        archive.writestr("__MACOSX/._a.md", "x")
        archive.writestr("sub/.DS_Store", "x")
        archive.writestr("~$draft.docx", "x")
        archive.writestr("a.md", "# A")
    members = members_of(path, tmp_path)
    assert [(m.name, m.reason) for m in members] == [("link.md", "it is a link"), ("a.md", None)]


def test_an_encrypted_member_is_left_out(tmp_path: Path) -> None:
    path = write_zip(tmp_path / "a.zip", {"secret.md": "x", "open.md": "y"})
    raw = bytearray(path.read_bytes())
    at = raw.index(b"PK\x01\x02")
    raw[at + 8] |= 1  # the encryption flag of the first directory entry
    path.write_bytes(raw)
    members = members_of(path, tmp_path)
    assert [(m.name, m.reason) for m in members] == [
        ("secret.md", "it is encrypted"), ("open.md", None)
    ]  # fmt: skip


def test_a_damaged_member_does_not_stop_the_others(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("bad.md", "original")
        archive.writestr("good.md", "good")
    path.write_bytes(path.read_bytes().replace(b"original", b"modified"))
    members = members_of(path, tmp_path)
    assert members[0].path is None and "damaged" in str(members[0].reason)
    assert members[1].reason is None


def test_german_names_without_the_utf8_flag_are_read(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Prüfung.md", "x")
    raw = path.read_bytes()
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        at = raw.index(signature) + offset
        flags = struct.unpack_from("<H", raw, at)[0] & ~0x800
        raw = raw[:at] + struct.pack("<H", flags) + raw[at + 2 :]
    path.write_bytes(raw)
    assert [m.name for m in members_of(path, tmp_path)] == ["Prüfung.md"]


@pytest.mark.parametrize(
    ("limits", "message"),
    [
        (ArchiveLimits(2, 1_000_000, 100, 500_000), "entries"),
        (ArchiveLimits(20, 10, 100, 500_000), "unpacks to"),
    ],
)
def test_a_limit_refuses_the_whole_archive(
    limits: ArchiveLimits, message: str, tmp_path: Path
) -> None:
    path = write_zip(tmp_path / "a.zip", {f"{i}.md": "content" for i in range(3)})
    with pytest.raises(ArchiveError, match=message):
        members_of(path, tmp_path, limits)
    assert not (tmp_path / "work").exists()


def test_a_high_compression_ratio_is_refused(tmp_path: Path) -> None:
    path = write_zip(tmp_path / "a.zip", {"zeros.txt": b"0" * (60 * 1024 * 1024)})
    with pytest.raises(ArchiveError, match="times its size"):
        members_of(path, tmp_path, ArchiveLimits(20, 1 << 40, 100, 1 << 40))


def test_a_member_list_is_refused_before_it_is_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_zip(tmp_path / "a.zip", {"a.md": "x"})
    raw = bytearray(path.read_bytes())
    at = raw.rindex(b"PK\x05\x06")
    struct.pack_into("<L", raw, at + 12, 50_000_000)
    path.write_bytes(raw)
    monkeypatch.setattr(zipfile, "ZipFile", lambda *_: pytest.fail("the list was loaded"))
    with pytest.raises(ArchiveError, match="member list"):
        members_of(path, tmp_path)


def test_the_pre_check_reads_the_end_record_zipfile_reads(tmp_path: Path) -> None:
    """zip64 with extensible data: a decoy record right in front of the locator."""
    path = write_zip(tmp_path / "a.zip", {f"f{number}.md": "x" for number in range(30)})
    end = struct.Struct("<4s4H2LH")
    wide = struct.Struct("<4sQ2H2L4Q")
    raw = path.read_bytes()
    _, _, _, _, total, size, offset, _ = end.unpack(raw[-end.size :])
    body = raw[: -end.size]
    decoy = wide.pack(b"PK\x06\x06", 44, 45, 45, 0, 0, 1, 1, 46, offset)
    real = wide.pack(b"PK\x06\x06", 44 + len(decoy), 45, 45, 0, 0, total, total, size, offset)
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, len(body), 1)
    tail = end.pack(b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
    path.write_bytes(body + real + decoy + locator + tail)
    try:
        with zipfile.ZipFile(path) as archive:
            loaded = len(archive.infolist())
    except zipfile.BadZipFile:
        loaded = 0
    # Older Python releases go by the decoy themselves.
    if loaded > LIMITS.max_entries:
        with pytest.raises(ArchiveError, match="lists"):
            _check_directory(path, LIMITS)


def test_a_file_that_is_no_archive_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    path.write_bytes(b"no archive")
    with pytest.raises(ArchiveError, match="not a readable"):
        members_of(path, tmp_path)


# ── through a run ────────────────────────────────────────────────────────────


def test_without_the_option_an_archive_stays_unsupported(engine: EngineHarness) -> None:
    write_zip(engine.docs_dir / "export.zip", {"a.md": "# A"})
    engine.runner.run_job(engine.local_job(), "manual_rest")
    assert engine.sources_in_qdrant() == set()
    row = engine.state.get_document("job-a", SOURCE)
    assert row is not None and row.status == "skipped_unsupported"


def test_every_file_becomes_a_document_with_the_rights_of_the_archive(
    engine: EngineHarness,
) -> None:
    write_zip(
        engine.docs_dir / "hr" / "export.zip",
        {"plans/2026.md": "# Plan\n\ntext", "list.csv": "a;b\n1;2", "inner.zip": b"PK"},
    )
    job = engine.local_job(
        expand_archives=True,
        target={"collection": "col-a", "acl_rules": [{"prefix": "hr", "groups": ["/hr"]}]},
    )
    run = engine.runner.run_job(job, "manual_rest")
    base = "local://docs/hr/export.zip"
    assert run.status == "success" and run.docs_indexed == 2
    assert engine.sources_in_qdrant() == {f"{base}!plans/2026.md", f"{base}!list.csv"}
    payload = next(p for p in engine.payloads() if p["source"].endswith("2026.md"))
    assert payload["acl_groups"] == ["/hr"]
    assert payload["rel_path"] == "hr/export.zip!plans/2026.md"
    assert payload["file_name"] == "2026.md"
    assert payload["section"] == "Plan"
    # An archive in an archive is not unpacked.
    inner = engine.state.get_document("job-a", f"{base}!inner.zip")
    assert inner is not None and inner.status == "skipped_unsupported"


def test_only_the_changed_file_is_embedded_again(engine: EngineHarness) -> None:
    path = engine.docs_dir / "export.zip"
    job = engine.local_job(expand_archives=True)
    write_zip(path, {"a.md": "# A\n\nalpha", "b.md": "# B\n\nbeta", "c.md": "# C\n\ngamma"})
    engine.runner.run_job(job, "manual_rest")
    before = len(engine.embeddings.texts_embedded)

    second = engine.runner.run_job(job, "manual_rest")
    assert second.docs_unchanged == 1  # the archive, not opened at all

    write_zip(path, {"a.md": "# A\n\nalpha", "b.md": "# B\n\nchanged text"})
    third = engine.runner.run_job(job, "manual_rest")
    embedded = engine.embeddings.texts_embedded[before:]
    assert any("changed text" in text for text in embedded)
    assert not any("alpha" in text for text in embedded)
    assert third.docs_deleted == 1
    assert engine.sources_in_qdrant() == {f"{SOURCE}!a.md", f"{SOURCE}!b.md"}


def test_a_refused_archive_keeps_what_was_indexed(engine: EngineHarness) -> None:
    path = engine.docs_dir / "export.zip"
    job = engine.local_job(expand_archives=True)
    write_zip(path, {"a.md": "# A"})
    engine.runner.run_job(job, "manual_rest")

    path.write_bytes(b"broken archive")
    run = engine.runner.run_job(job, "manual_rest")
    assert run.docs_failed == 1 and run.docs_deleted == 0
    assert engine.sources_in_qdrant() == {f"{SOURCE}!a.md"}
    row = engine.state.get_document("job-a", SOURCE)
    assert row is not None and row.status == "failed_extract"


def test_a_vanished_archive_takes_its_documents_along(engine: EngineHarness) -> None:
    path = engine.docs_dir / "export.zip"
    engine.write_doc("stays.md", "# Stays")
    job = engine.local_job(expand_archives=True, safety={"max_delete_ratio": 1.0})
    write_zip(path, {"a.md": "# A"})
    engine.runner.run_job(job, "manual_rest")
    path.unlink()
    engine.runner.run_job(job, "manual_rest")
    assert engine.sources_in_qdrant() == {"local://docs/stays.md"}


def test_switching_the_option_off_removes_the_documents(engine: EngineHarness) -> None:
    write_zip(engine.docs_dir / "export.zip", {"a.md": "# A"})
    engine.runner.run_job(engine.local_job(expand_archives=True), "manual_rest")
    assert engine.sources_in_qdrant() == {f"{SOURCE}!a.md"}
    engine.runner.run_job(engine.local_job(), "manual_rest")
    assert engine.sources_in_qdrant() == set()


def test_a_full_run_keeps_every_document(engine: EngineHarness) -> None:
    write_zip(engine.docs_dir / "export.zip", {"a.md": "# A", "b.md": "# B"})
    job = engine.local_job(expand_archives=True)
    engine.runner.run_job(job, "manual_rest")
    engine.runner.run_job(job, "manual_rest", mode="full")
    assert engine.sources_in_qdrant() == {f"{SOURCE}!a.md", f"{SOURCE}!b.md"}


def test_excludes_and_blocks_apply_inside_an_archive(engine: EngineHarness) -> None:
    write_zip(engine.docs_dir / "export.zip", {"a.md": "# A", "draft/b.md": "# B", "c.md": "# C"})
    engine.state.block_document("job-a", f"{SOURCE}!c.md", None, None)
    job = engine.local_job(
        expand_archives=True, filters={"include": ["**/*.zip"], "exclude": ["**/draft/**"]}
    )
    engine.runner.run_job(job, "manual_rest")
    assert engine.sources_in_qdrant() == {f"{SOURCE}!a.md"}

    # Changed excludes reach an archive that did not change itself.
    engine.runner.run_job(
        engine.local_job(expand_archives=True, filters={"exclude": ["**/a.md"]}), "manual_rest"
    )
    assert engine.sources_in_qdrant() == {f"{SOURCE}!draft/b.md"}


def test_a_new_archive_waits_for_review_as_a_whole(engine: EngineHarness) -> None:
    write_zip(engine.docs_dir / "export.zip", {"a.md": "# A", "b.md": "# B"})
    job = engine.local_job(expand_archives=True, review="new")
    engine.runner.run_job(job, "manual_rest")
    assert engine.sources_in_qdrant() == set()
    assert engine.state.sources_with_status("job-a", "pending_review") == {SOURCE}
    engine.state.approve_documents("job-a", [SOURCE], "admin")
    engine.runner.run_job(job, "manual_rest")
    assert engine.sources_in_qdrant() == {f"{SOURCE}!a.md", f"{SOURCE}!b.md"}


def test_a_flagged_file_waits_and_is_indexed_once_approved(engine: EngineHarness) -> None:
    garbled = "Ã¤Ã¶Ã¼ text " * 60
    write_zip(engine.docs_dir / "export.zip", {"good.md": "# Good", "bad.txt": garbled})
    job = engine.local_job(expand_archives=True, review="flagged")
    engine.runner.run_job(job, "manual_rest")
    assert engine.sources_in_qdrant() == {f"{SOURCE}!good.md"}
    bad = f"{SOURCE}!bad.txt"
    assert engine.state.sources_with_status("job-a", "pending_review") == {bad}
    engine.state.approve_documents("job-a", [bad], "admin")
    engine.runner.run_job(job, "manual_rest")
    assert bad in engine.sources_in_qdrant()


def test_a_dry_run_writes_nothing(engine: EngineHarness) -> None:
    write_zip(engine.docs_dir / "export.zip", {"a.md": "# A"})
    run = engine.runner.run_job(engine.local_job(expand_archives=True), "manual_rest", dry_run=True)
    assert run.docs_indexed == 1
    assert engine.state.list_sources("job-a") == set()
    assert "col-a" not in engine.qdrant.collections


def test_changed_limits_read_a_refused_archive_again(engine: EngineHarness) -> None:
    job = engine.local_job(expand_archives=True)
    base = job_params_sha(job, engine.settings)
    wider = engine.settings.model_copy(update={"archive_max_entries": 9})
    assert archive_params(base, job, engine.settings) != archive_params(base, job, wider)
    # The limit for one file leaves files out as well.
    larger = engine.settings.model_copy(update={"max_file_bytes": 1})
    assert archive_params(base, job, engine.settings) != archive_params(base, job, larger)


# ── duplicates ───────────────────────────────────────────────────────────────


def test_the_same_text_under_two_names_is_reported(api: ApiHarness) -> None:
    env = api.env
    env.write_doc("a.md", "# Same\n\ntext")
    env.write_doc("copy.md", "# Same\n\ntext")
    env.write_doc("other.md", "# Other")
    api.write_jobs_yaml(api.default_job())
    api.client.post("/v1/config/reload", headers=AUTH)
    env.runner.run_job(env.local_job(), "manual_rest")
    answer = api.client.get("/v1/jobs/job-a/duplicates", headers=AUTH).json()
    assert answer["total"] == 1
    assert [d["rel_path"] for d in answer["items"][0]["documents"]] == ["a.md", "copy.md"]
    assert api.client.get("/v1/jobs/none/duplicates", headers=AUTH).status_code == 404
    assert api.client.get("/v1/jobs/job-a/duplicates").status_code == 401


def test_an_expanded_archive_is_no_document_for_change_events(engine: EngineHarness) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.md", "# A")
    (engine.docs_dir / "export.zip").write_bytes(buffer.getvalue())
    engine.runner.run_job(engine.local_job(expand_archives=True), "manual_rest")
    engine.state.seed_change_ledger("job-a")
    assert set(engine.state.ledger_sources("job-a")) == {f"{SOURCE}!a.md"}


# ── edges of a run ───────────────────────────────────────────────────────────


def test_rights_withdrawn_after_a_first_read_that_broke_off_reach_every_file(
    engine: EngineHarness,
) -> None:
    """The archive has no row of its own yet, its files do."""
    write_zip(engine.docs_dir / "export.zip", {"a.md": "# A\n\nalpha", "b.md": "# B\n\nbeta"})
    wide = engine.local_job(
        expand_archives=True, target={"collection": "col-a", "acl_groups": ["/all"]}
    )
    engine.embeddings.fail_after_texts = 1
    first = engine.runner.run_job(wide, "manual_rest")
    assert first.status == "failed"
    assert engine.sources_in_qdrant() == {f"{SOURCE}!a.md"}

    engine.embeddings.fail_after_texts = None
    narrow = engine.local_job(
        expand_archives=True, target={"collection": "col-a", "acl_groups": ["/hr"]}
    )
    engine.runner.run_job(narrow, "manual_rest")
    assert {tuple(p["acl_groups"]) for p in engine.payloads()} == {("/hr",)}


def test_append_indexes_an_approved_file_and_updates_none(engine: EngineHarness) -> None:
    path = engine.docs_dir / "export.zip"
    garbled = "Ã¤Ã¶Ã¼ text " * 60
    write_zip(path, {"good.md": "# Good\n\nfirst", "bad.txt": garbled})
    job = engine.local_job(expand_archives=True, review="flagged", mode="append")
    engine.runner.run_job(job, "manual_rest")
    bad = f"{SOURCE}!bad.txt"
    engine.state.approve_documents("job-a", [bad], "admin")

    write_zip(path, {"good.md": "# Good\n\nchanged since"})
    engine.runner.run_job(job, "manual_rest")
    assert bad not in engine.sources_in_qdrant()  # gone from the archive before it was read

    write_zip(path, {"good.md": "# Good\n\nchanged since", "bad.txt": garbled})
    run = engine.runner.run_job(job, "manual_rest")
    assert bad in engine.sources_in_qdrant()
    good = [p["text"] for p in engine.payloads() if p["source"] == f"{SOURCE}!good.md"]
    assert any("first" in text for text in good)  # append never updates
    assert run.docs_deleted == 0

    upsert = engine.local_job(expand_archives=True, review="flagged")
    engine.runner.run_job(upsert, "manual_rest")
    good = [p["text"] for p in engine.payloads() if p["source"] == f"{SOURCE}!good.md"]
    assert any("changed since" in text for text in good)  # and a later upsert still does


def test_a_blocked_file_written_back_by_a_concurrent_run_is_removed(
    engine: EngineHarness,
) -> None:
    write_zip(engine.docs_dir / "export.zip", {"a.md": "# A", "b.md": "# B"})
    job = engine.local_job(expand_archives=True)
    engine.runner.run_job(job, "manual_rest")
    blocked = f"{SOURCE}!b.md"
    row = engine.state.get_document("job-a", blocked)
    assert row is not None
    # Blocked while a run was embedding it: the row and the points come back.
    engine.state.block_document("job-a", blocked, None, None)
    engine.state.upsert_document(row)

    engine.runner.run_job(job, "manual_rest")
    assert engine.sources_in_qdrant() == {f"{SOURCE}!a.md"}
    assert engine.state.get_document("job-a", blocked) is None


@pytest.mark.parametrize("compression", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_a_damaged_compressed_member_does_not_stop_the_others(
    compression: int, tmp_path: Path
) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w", compression) as archive:
        archive.writestr("bad.md", "damaged " * 200)
        archive.writestr("good.md", "good")
    raw = bytearray(path.read_bytes())
    start = 30 + len("bad.md")
    for at in range(start + 4, start + 24):
        raw[at] ^= 0xFF
    path.write_bytes(raw)
    members = members_of(path, tmp_path)
    assert [(m.name, m.reason is None) for m in members] == [("bad.md", False), ("good.md", True)]
