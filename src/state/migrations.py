"""Forward-only schema migrations.

Applied at store construction inside a single explicit transaction. Every
applied version is recorded in ``schema_migrations``, and any known version
missing there is applied, also below the highest one; ``schema_meta.
schema_version`` holds the highest. A database written by a newer release, or
with a version this release does not know, refuses to open instead of guessing.

Statements are stored individually (not as one script) because
``executescript`` would issue an implicit COMMIT and break transactionality.
"""

import sqlite3

SCHEMA_VERSION_KEY = "schema_version"

_V1: tuple[str, ...] = (
    """
    CREATE TABLE documents (
      job_id       TEXT    NOT NULL,
      collection   TEXT    NOT NULL,
      source       TEXT    NOT NULL,
      rel_path     TEXT    NOT NULL,
      size         INTEGER NOT NULL,
      mtime_ns     INTEGER NOT NULL,
      content_sha  TEXT    NOT NULL,
      text_sha     TEXT,
      params_sha   TEXT    NOT NULL,
      media_type   TEXT,
      chunk_count  INTEGER NOT NULL DEFAULT 0,
      status       TEXT    NOT NULL,
      last_error   TEXT,
      last_run_id  TEXT    NOT NULL,
      indexed_at   TEXT    NOT NULL,
      PRIMARY KEY (job_id, source)
    )
    """,
    "CREATE INDEX idx_documents_collection ON documents(collection, source)",
    """
    CREATE TABLE runs (
      run_id TEXT PRIMARY KEY,
      job_id TEXT NOT NULL,
      mode TEXT NOT NULL,
      full_scope TEXT,
      trigger TEXT NOT NULL,
      started_at TEXT NOT NULL,
      finished_at TEXT,
      status TEXT NOT NULL,
      sync_status TEXT,
      sync_stderr_tail TEXT,
      files_seen INTEGER DEFAULT 0,
      docs_indexed INTEGER DEFAULT 0,
      docs_unchanged INTEGER DEFAULT 0,
      docs_skipped_changed INTEGER DEFAULT 0,
      docs_failed INTEGER DEFAULT 0,
      docs_deleted INTEGER DEFAULT 0,
      chunks_upserted INTEGER DEFAULT 0,
      bytes_read INTEGER DEFAULT 0,
      embed_calls INTEGER DEFAULT 0,
      error TEXT
    )
    """,
    "CREATE INDEX idx_runs_job ON runs(job_id, started_at DESC)",
    """
    CREATE TABLE run_events (
      run_id TEXT NOT NULL,
      seq INTEGER NOT NULL,
      ts TEXT NOT NULL,
      level TEXT NOT NULL,
      source TEXT,
      message TEXT NOT NULL,
      PRIMARY KEY (run_id, seq)
    )
    """,
    "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)

# V2: what a run is doing while it works. The counters used to be written once, when a
# run ended, so a client could not tell a run that is syncing from one that is stuck, nor
# a dry run from a real one. All four columns are additive; an older release refuses a
# database at this version (see SchemaVersionError), so the move is one way.
_V2: tuple[str, ...] = (
    "ALTER TABLE runs ADD COLUMN dry_run INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE runs ADD COLUMN files_done INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE runs ADD COLUMN phase TEXT",
    "ALTER TABLE runs ADD COLUMN current TEXT",
)

# V3: the hash of a document's access fields (acl_tags, acl_users, acl_groups) as last
# written to Qdrant. A difference on an unchanged document is applied with set_payload,
# without re-embedding. NULL means "no access fields", which is what every row written
# before this column existed had unless acl_tags were set (see engine.runner).
_V3: tuple[str, ...] = ("ALTER TABLE documents ADD COLUMN rights_sha TEXT",)

# V4: the rights a rights provider derived for a job at its last run, as JSON, so a
# client can show which folder is readable by whom without running anything.
_V4: tuple[str, ...] = (
    """
    CREATE TABLE job_rights (
      job_id      TEXT PRIMARY KEY,
      run_id      TEXT NOT NULL,
      derived_at  TEXT NOT NULL,
      rights      TEXT NOT NULL
    )
    """,
)

# V5: which extractor produced a document's text (native, tika, docling), for the
# document listing. NULL for every row written before the column existed and for rows
# that never reached an extractor (too large, failed extraction).
_V5: tuple[str, ...] = ("ALTER TABLE documents ADD COLUMN extraction TEXT",)

# V6: curation of what becomes searchable. Kept apart from `documents`, whose rows a
# full run deletes, so a decision outlives it:
# - document_quality: why the text of a document looks empty or garbled (cleared
#   together with its documents row);
# - document_approvals: documents released from review, so a job in review mode
#   indexes them;
# - document_blocks: documents taken out of the index that no run may bring back;
# - change_ledger: the content hash last announced per document, so a run can tell
#   an added document from an updated one (only kept while change events are on);
# - change_outbox: change events waiting for delivery, retried from here.
_V6: tuple[str, ...] = (
    """
    CREATE TABLE document_quality (
      job_id      TEXT NOT NULL,
      source      TEXT NOT NULL,
      flags       TEXT NOT NULL,
      detail      TEXT,
      run_id      TEXT NOT NULL,
      flagged_at  TEXT NOT NULL,
      PRIMARY KEY (job_id, source)
    )
    """,
    """
    CREATE TABLE document_approvals (
      job_id       TEXT NOT NULL,
      source       TEXT NOT NULL,
      approved_by  TEXT,
      approved_at  TEXT NOT NULL,
      PRIMARY KEY (job_id, source)
    )
    """,
    """
    CREATE TABLE document_blocks (
      job_id      TEXT NOT NULL,
      source      TEXT NOT NULL,
      reason      TEXT,
      blocked_by  TEXT,
      blocked_at  TEXT NOT NULL,
      PRIMARY KEY (job_id, source)
    )
    """,
    """
    CREATE TABLE change_ledger (
      job_id       TEXT NOT NULL,
      source       TEXT NOT NULL,
      collection   TEXT NOT NULL,
      content_sha  TEXT NOT NULL,
      PRIMARY KEY (job_id, source)
    )
    """,
    """
    CREATE TABLE change_outbox (
      event_id         TEXT PRIMARY KEY,
      job_id           TEXT NOT NULL,
      run_id           TEXT,
      type             TEXT NOT NULL,
      body             TEXT NOT NULL,
      created_at       REAL NOT NULL,
      attempts         INTEGER NOT NULL DEFAULT 0,
      next_attempt_at  REAL NOT NULL,
      state            TEXT NOT NULL,
      last_status      INTEGER,
      last_error       TEXT
    )
    """,
    "CREATE INDEX idx_change_outbox_due ON change_outbox(state, next_attempt_at)",
)

# V7: the rows of a collection that is being rebuilt. The run writes the rows of the
# new points into `documents`; these come back if it is given up (engine.rebuild). A
# column added to `documents` has to be added here as well.
_V7: tuple[str, ...] = (
    # Spelled out, not copied from `documents`: which columns that table has at this
    # point depends on the order the versions arrived in.
    """
    CREATE TABLE documents_parked (
      job_id       TEXT    NOT NULL,
      collection   TEXT    NOT NULL,
      source       TEXT    NOT NULL,
      rel_path     TEXT    NOT NULL,
      size         INTEGER NOT NULL,
      mtime_ns     INTEGER NOT NULL,
      content_sha  TEXT    NOT NULL,
      text_sha     TEXT,
      params_sha   TEXT    NOT NULL,
      media_type   TEXT,
      chunk_count  INTEGER NOT NULL DEFAULT 0,
      status       TEXT    NOT NULL,
      last_error   TEXT,
      last_run_id  TEXT    NOT NULL,
      indexed_at   TEXT    NOT NULL,
      rights_sha   TEXT,
      extraction   TEXT,
      PRIMARY KEY (job_id, source)
    )
    """,
)

MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (1, _V1),
    (2, _V2),
    (3, _V3),
    (4, _V4),
    (5, _V5),
    (6, _V6),
    (7, _V7),
)

LATEST_VERSION = MIGRATIONS[-1][0]


class SchemaVersionError(Exception):
    """The database was written by a newer release."""


def current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
    ).fetchone()
    if row is None:
        return 0
    value = conn.execute(
        "SELECT value FROM schema_meta WHERE key = ?", (SCHEMA_VERSION_KEY,)
    ).fetchone()
    return int(value[0]) if value else 0


_APPLIED_TABLE = """
    CREATE TABLE IF NOT EXISTS schema_migrations (
      version     INTEGER PRIMARY KEY,
      applied_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
    )
"""


def applied_versions(conn: sqlite3.Connection) -> set[int]:
    """The migrations a database has received, each recorded on its own."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if row is None:
        # Written before versions were recorded one by one: such a release applied
        # every migration up to its stored version, so the known ones up to it count.
        version = current_version(conn)
        return {target for target, _ in MIGRATIONS if target <= version}
    return {int(each[0]) for each in conn.execute("SELECT version FROM schema_migrations")}


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Apply every known migration the database has not received. Requires autocommit.

    Each version is recorded on its own, so a migration whose number is below one
    already applied still runs: versions are assigned on parallel branches and do
    not necessarily arrive in numeric order. ``schema_version`` keeps the highest
    applied version, so an older release still refuses a newer database.
    """
    version = current_version(conn)
    known = {target for target, _ in MIGRATIONS}
    applied = applied_versions(conn)
    if version > LATEST_VERSION or applied - known:
        unknown = sorted(applied - known) or [version]
        raise SchemaVersionError(
            f"state database has schema version(s) {unknown} this release does not know; "
            f"it supports at most {LATEST_VERSION}"
        )
    pending = [(target, statements) for target, statements in MIGRATIONS if target not in applied]
    recorded = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if not pending and recorded is not None:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_APPLIED_TABLE)
        for target in sorted(applied):
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version) VALUES (?)", (target,)
            )
        for target, statements in pending:
            for statement in statements:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_migrations (version) VALUES (?)", (target,))
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
            (SCHEMA_VERSION_KEY, str(max(applied | {t for t, _ in pending}))),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
