"""Forward-only schema migrations.

Applied at store construction inside a single explicit transaction; the
current version lives in ``schema_meta.schema_version``. A database written
by a newer release refuses to open instead of guessing.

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
#
# The number is above the ones taken on other branches of the same release (4, 5):
# apply_migrations never goes back for a lower number.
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

MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (1, _V1),
    (2, _V2),
    (3, _V3),
    (6, _V6),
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


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Bring the schema up to LATEST_VERSION. Requires autocommit mode."""
    version = current_version(conn)
    if version > LATEST_VERSION:
        raise SchemaVersionError(
            f"state database schema is version {version}, "
            f"but this release supports at most {LATEST_VERSION}"
        )
    pending = [(target, statements) for target, statements in MIGRATIONS if target > version]
    if not pending:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for target, statements in pending:
            for statement in statements:
                conn.execute(statement)
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                (SCHEMA_VERSION_KEY, str(target)),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
