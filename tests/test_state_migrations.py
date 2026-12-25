"""Schema migrations: idempotent, forward-only, refuse newer databases."""

import sqlite3
from pathlib import Path

import pytest

from state import StateStore
from state.migrations import LATEST_VERSION, SchemaVersionError, current_version


def test_fresh_database_is_latest(tmp_path: Path) -> None:
    db_path = tmp_path / "ingest.db"
    store = StateStore(db_path)
    store.close()
    conn = sqlite3.connect(db_path)
    try:
        assert current_version(conn) == LATEST_VERSION
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"documents", "runs", "run_events", "schema_meta"} <= tables
    finally:
        conn.close()


def test_reopen_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "ingest.db"
    StateStore(db_path).close()
    store = StateStore(db_path)  # second open must not re-run migrations
    store.close()
    conn = sqlite3.connect(db_path)
    try:
        assert current_version(conn) == LATEST_VERSION
    finally:
        conn.close()


def test_newer_schema_refused(tmp_path: Path) -> None:
    db_path = tmp_path / "ingest.db"
    StateStore(db_path).close()
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE schema_meta SET value = ? WHERE key = 'schema_version'",
        (str(LATEST_VERSION + 1),),
    )
    conn.commit()
    conn.close()
    with pytest.raises(SchemaVersionError):
        StateStore(db_path)


def test_a_v1_database_gains_the_progress_columns_and_keeps_its_runs(tmp_path: Path) -> None:
    """The upgrade path of an existing installation: V1 rows survive with defaults."""
    from state.migrations import _V1

    db_path = tmp_path / "ingest.db"
    conn = sqlite3.connect(db_path, isolation_level=None)
    for statement in _V1:
        conn.execute(statement)
    conn.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', '1')")
    conn.execute(
        "INSERT INTO runs (run_id, job_id, mode, trigger, started_at, status) "
        "VALUES ('old', 'job-a', 'upsert', 'cron', '2026-08-01T00:00:00+00:00', 'success')"
    )
    conn.close()

    store = StateStore(db_path)
    try:
        old = store.get_run("old")
        assert old is not None
        assert (old.dry_run, old.files_done, old.phase, old.current) == (False, 0, None, None)
    finally:
        store.close()
    conn = sqlite3.connect(db_path)
    try:
        assert current_version(conn) == LATEST_VERSION == 7
    finally:
        conn.close()


def test_a_v2_database_gains_the_rights_hash_and_keeps_its_documents(tmp_path: Path) -> None:
    """Documents written before v3 read back with no rights hash."""
    from state.migrations import _V1, _V2

    db_path = tmp_path / "ingest.db"
    conn = sqlite3.connect(db_path, isolation_level=None)
    for statement in (*_V1, *_V2):
        conn.execute(statement)
    conn.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', '2')")
    conn.execute(
        "INSERT INTO documents (job_id, collection, source, rel_path, size, mtime_ns, "
        "content_sha, params_sha, status, last_run_id, indexed_at) VALUES "
        "('job-a', 'col-a', 'local://a/x.md', 'x.md', 1, 1, 'c', 'p', 'indexed', 'r', 't')"
    )
    conn.close()

    store = StateStore(db_path)
    try:
        row = store.get_document("job-a", "local://a/x.md")
        assert row is not None
        assert row.rights_sha is None
        row.rights_sha = "abc"
        store.upsert_document(row)
        again = store.get_document("job-a", "local://a/x.md")
        assert again is not None and again.rights_sha == "abc"
    finally:
        store.close()


def test_a_lower_version_arriving_after_a_higher_one_is_still_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Versions come from parallel branches: v4 and v5 may land after v6 ran."""
    from state import migrations

    full = migrations.MIGRATIONS
    db_path = tmp_path / "ingest.db"
    monkeypatch.setattr(
        migrations, "MIGRATIONS", tuple(m for m in full if m[0] not in (4, 5))
    )
    StateStore(db_path).close()  # all but 4 and 5 applied
    monkeypatch.setattr(migrations, "MIGRATIONS", full)

    StateStore(db_path).close()
    StateStore(db_path).close()  # and only once

    conn = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert "job_rights" in tables
        columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
        assert "extraction" in columns
        parked = {row[1] for row in conn.execute("PRAGMA table_info(documents_parked)")}
        assert parked == columns
        assert migrations.applied_versions(conn) == {1, 2, 3, 4, 5, 6, 7}
        assert current_version(conn) == 7
    finally:
        conn.close()


def test_a_database_from_before_the_record_counts_its_stored_version(tmp_path: Path) -> None:
    """Upgrade from a release that kept only schema_version: nothing runs twice."""
    from state.migrations import _V1, _V2, _V3, applied_versions

    db_path = tmp_path / "ingest.db"
    conn = sqlite3.connect(db_path, isolation_level=None)
    for statement in (*_V1, *_V2, *_V3):
        conn.execute(statement)
    conn.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', '3')")
    conn.close()

    StateStore(db_path).close()

    conn = sqlite3.connect(db_path)
    try:
        assert applied_versions(conn) == {1, 2, 3, 4, 5, 6, 7}
        assert current_version(conn) == LATEST_VERSION
    finally:
        conn.close()


def test_an_unknown_recorded_version_is_refused(tmp_path: Path) -> None:
    db_path = tmp_path / "ingest.db"
    StateStore(db_path).close()
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO schema_migrations (version) VALUES (8)")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaVersionError):
        StateStore(db_path)


def test_a_v3_database_gains_the_extraction_column_as_null(tmp_path: Path) -> None:
    """Rows written before the extractor was recorded answer None, not a guess."""
    from state.migrations import _V1, _V2, _V3

    db_path = tmp_path / "ingest.db"
    conn = sqlite3.connect(db_path, isolation_level=None)
    for statement in (*_V1, *_V2, *_V3):
        conn.execute(statement)
    conn.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', '3')")
    conn.execute(
        "INSERT INTO documents (job_id, collection, source, rel_path, size, mtime_ns, "
        "content_sha, params_sha, status, last_run_id, indexed_at) VALUES "
        "('job-a', 'col-a', 'local://a/x.pdf', 'x.pdf', 1, 1, 'c', 'p', 'indexed', 'r', "
        "'2026-08-01T00:00:00+00:00')"
    )
    conn.close()

    store = StateStore(db_path)
    try:
        row = store.get_document("job-a", "local://a/x.pdf")
        assert row is not None
        assert row.extraction is None
        assert row.params_sha == "p"
    finally:
        store.close()
