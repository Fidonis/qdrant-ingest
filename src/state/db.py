"""The SQLite state store.

One connection per thread (WAL allows concurrent readers plus one writer),
every write inside an explicit ``BEGIN IMMEDIATE`` so lock acquisition fails
fast and deterministically instead of upgrading mid-transaction. Connections
run in autocommit (``isolation_level=None``); transaction boundaries are
always explicit.
"""

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from state.migrations import apply_migrations
from state.models import DocumentRow, RunEvent, RunRow


def now_iso() -> str:
    """Current UTC time in the ISO8601 format used across the store."""
    return datetime.now(tz=UTC).isoformat()


def parse_instant(value: str) -> datetime:
    """Read an ISO8601 instant from a client; a time without an offset is UTC.

    Raises ``ValueError`` for anything that is not a date or a date and time.
    """
    parsed = datetime.fromisoformat(value.strip())
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def instant_iso(moment: datetime) -> str:
    """The stored form of an instant, so that strings sort the way the times do.

    Stored times are UTC with an explicit ``+00:00`` and no fraction when it is zero;
    comparing them as text is only right for values written the same way, so a bound
    has to go through here (a ``Z`` suffix would sort after the fraction of the same
    second).
    """
    return moment.astimezone(UTC).isoformat()


_DOCUMENT_COLUMNS = (
    "job_id, collection, source, rel_path, size, mtime_ns, content_sha, text_sha, "
    "params_sha, media_type, chunk_count, status, last_error, last_run_id, indexed_at, "
    "rights_sha, extraction"
)

_RUN_COLUMNS = (
    "run_id, job_id, mode, full_scope, trigger, started_at, finished_at, status, "
    "sync_status, sync_stderr_tail, files_seen, docs_indexed, docs_unchanged, "
    "docs_skipped_changed, docs_failed, docs_deleted, chunks_upserted, bytes_read, "
    "embed_calls, error, dry_run, files_done, phase, current"
)


def _document_from_row(row: sqlite3.Row) -> DocumentRow:
    return DocumentRow(
        job_id=row["job_id"],
        collection=row["collection"],
        source=row["source"],
        rel_path=row["rel_path"],
        size=row["size"],
        mtime_ns=row["mtime_ns"],
        content_sha=row["content_sha"],
        text_sha=row["text_sha"],
        params_sha=row["params_sha"],
        media_type=row["media_type"],
        chunk_count=row["chunk_count"],
        status=row["status"],
        last_error=row["last_error"],
        last_run_id=row["last_run_id"],
        indexed_at=row["indexed_at"],
        rights_sha=row["rights_sha"],
        extraction=row["extraction"],
    )


def _run_from_row(row: sqlite3.Row) -> RunRow:
    return RunRow(
        run_id=row["run_id"],
        job_id=row["job_id"],
        mode=row["mode"],
        full_scope=row["full_scope"],
        trigger=row["trigger"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        status=row["status"],
        sync_status=row["sync_status"],
        sync_stderr_tail=row["sync_stderr_tail"],
        files_seen=row["files_seen"],
        docs_indexed=row["docs_indexed"],
        docs_unchanged=row["docs_unchanged"],
        docs_skipped_changed=row["docs_skipped_changed"],
        docs_failed=row["docs_failed"],
        docs_deleted=row["docs_deleted"],
        chunks_upserted=row["chunks_upserted"],
        bytes_read=row["bytes_read"],
        embed_calls=row["embed_calls"],
        error=row["error"],
        dry_run=bool(row["dry_run"]),
        files_done=row["files_done"],
        phase=row["phase"],
        current=row["current"],
    )


class StateStore:
    """Thread-safe access to the ingest state database."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        # Bootstrap connection applies migrations before anything else runs.
        apply_migrations(self._conn())

    def _conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self._db_path), isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def close(self) -> None:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # ── documents ────────────────────────────────────────────────────────────

    def get_document(self, job_id: str, source: str) -> DocumentRow | None:
        row = self._conn().execute(
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE job_id = ? AND source = ?",
            (job_id, source),
        ).fetchone()
        return _document_from_row(row) if row else None

    def upsert_document(self, doc: DocumentRow) -> None:
        with self._write() as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO documents ({_DOCUMENT_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    doc.job_id,
                    doc.collection,
                    doc.source,
                    doc.rel_path,
                    doc.size,
                    doc.mtime_ns,
                    doc.content_sha,
                    doc.text_sha,
                    doc.params_sha,
                    doc.media_type,
                    doc.chunk_count,
                    doc.status,
                    doc.last_error,
                    doc.last_run_id,
                    doc.indexed_at,
                    doc.rights_sha,
                    doc.extraction,
                ),
            )

    def delete_document(self, job_id: str, source: str) -> None:
        with self._write() as conn:
            conn.execute(
                "DELETE FROM documents WHERE job_id = ? AND source = ?", (job_id, source)
            )

    def delete_documents_for_job(self, job_id: str) -> int:
        with self._write() as conn:
            cursor = conn.execute("DELETE FROM documents WHERE job_id = ?", (job_id,))
            return cursor.rowcount

    def delete_documents_for_collection(self, collection: str) -> int:
        with self._write() as conn:
            cursor = conn.execute("DELETE FROM documents WHERE collection = ?", (collection,))
            return cursor.rowcount

    def list_documents(self, job_id: str) -> list[DocumentRow]:
        rows = self._conn().execute(
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE job_id = ? ORDER BY source",
            (job_id,),
        ).fetchall()
        return [_document_from_row(row) for row in rows]

    def list_sources(self, job_id: str) -> set[str]:
        rows = self._conn().execute(
            "SELECT source FROM documents WHERE job_id = ?", (job_id,)
        ).fetchall()
        return {row["source"] for row in rows}

    def count_documents(self, job_id: str) -> int:
        row = self._conn().execute(
            "SELECT COUNT(*) AS n FROM documents WHERE job_id = ?", (job_id,)
        ).fetchone()
        return int(row["n"])

    def document_totals(self, job_id: str) -> tuple[int, int]:
        """(tracked documents, chunks they hold) of a job, in one pass."""
        row = self._conn().execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(chunk_count), 0) AS chunks "
            "FROM documents WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        return int(row["n"]), int(row["chunks"])

    def count_documents_by_status(self, job_id: str) -> dict[str, int]:
        rows = self._conn().execute(
            "SELECT status, COUNT(*) AS n FROM documents WHERE job_id = ? GROUP BY status",
            (job_id,),
        ).fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    @staticmethod
    def _document_filter(
        job_id: str, status: str | None, query: str | None, run_id: str | None
    ) -> tuple[str, list[Any]]:
        clauses = ["job_id = ?"]
        params: list[Any] = [job_id]
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if run_id is not None:
            clauses.append("last_run_id = ?")
            params.append(run_id)
        if query:
            # LIKE metacharacters in the search text are literal characters.
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("rel_path LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        return " AND ".join(clauses), params

    def count_documents_filtered(
        self,
        job_id: str,
        *,
        status: str | None = None,
        query: str | None = None,
        run_id: str | None = None,
    ) -> int:
        where, params = self._document_filter(job_id, status, query, run_id)
        row = self._conn().execute(
            f"SELECT COUNT(*) AS n FROM documents WHERE {where}", params
        ).fetchone()
        return int(row["n"])

    def list_documents_page(
        self,
        job_id: str,
        *,
        status: str | None = None,
        query: str | None = None,
        run_id: str | None = None,
        order: str = "path",
        limit: int = 50,
        offset: int = 0,
    ) -> list[DocumentRow]:
        """One page of a job's tracked documents.

        ``order`` is ``path`` (case-insensitive, the default) or ``recent`` (newest
        indexed first). Anything else is a programming error, not user input: the
        REST layer validates it before it gets here.
        """
        orders = {"path": "rel_path COLLATE NOCASE, source", "recent": "indexed_at DESC, source"}
        where, params = self._document_filter(job_id, status, query, run_id)
        rows = self._conn().execute(
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE {where} "
            f"ORDER BY {orders[order]} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return [_document_from_row(row) for row in rows]

    def orphan_summary(self, known_job_ids: set[str]) -> list[dict[str, Any]]:
        """State rows whose job no longer exists in the catalog."""
        rows = self._conn().execute(
            "SELECT job_id, collection, COUNT(*) AS state_rows FROM documents "
            "GROUP BY job_id, collection ORDER BY job_id"
        ).fetchall()
        return [
            {
                "job_id": row["job_id"],
                "collection": row["collection"],
                "state_rows": row["state_rows"],
            }
            for row in rows
            if row["job_id"] not in known_job_ids
        ]

    # ── runs ─────────────────────────────────────────────────────────────────

    def create_run(self, run: RunRow) -> None:
        with self._write() as conn:
            conn.execute(
                f"INSERT INTO runs ({_RUN_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run.run_id,
                    run.job_id,
                    run.mode,
                    run.full_scope,
                    run.trigger,
                    run.started_at,
                    run.finished_at,
                    run.status,
                    run.sync_status,
                    run.sync_stderr_tail,
                    run.files_seen,
                    run.docs_indexed,
                    run.docs_unchanged,
                    run.docs_skipped_changed,
                    run.docs_failed,
                    run.docs_deleted,
                    run.chunks_upserted,
                    run.bytes_read,
                    run.embed_calls,
                    run.error,
                    int(run.dry_run),
                    run.files_done,
                    run.phase,
                    run.current,
                ),
            )

    def update_run(self, run: RunRow) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE runs SET mode = ?, full_scope = ?, finished_at = ?, status = ?, "
                "sync_status = ?, sync_stderr_tail = ?, files_seen = ?, docs_indexed = ?, "
                "docs_unchanged = ?, docs_skipped_changed = ?, docs_failed = ?, "
                "docs_deleted = ?, chunks_upserted = ?, bytes_read = ?, embed_calls = ?, "
                "error = ?, dry_run = ?, files_done = ?, phase = ?, current = ? "
                "WHERE run_id = ?",
                (
                    run.mode,
                    run.full_scope,
                    run.finished_at,
                    run.status,
                    run.sync_status,
                    run.sync_stderr_tail,
                    run.files_seen,
                    run.docs_indexed,
                    run.docs_unchanged,
                    run.docs_skipped_changed,
                    run.docs_failed,
                    run.docs_deleted,
                    run.chunks_upserted,
                    run.bytes_read,
                    run.embed_calls,
                    run.error,
                    int(run.dry_run),
                    run.files_done,
                    run.phase,
                    run.current,
                    run.run_id,
                ),
            )

    def get_run(self, run_id: str) -> RunRow | None:
        row = self._conn().execute(
            f"SELECT {_RUN_COLUMNS} FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return _run_from_row(row) if row else None

    def list_runs(
        self,
        job_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        since: str | None = None,
    ) -> list[RunRow]:
        clauses = []
        params: list[Any] = []
        if job_id is not None:
            clauses.append("job_id = ?")
            params.append(job_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if since is not None:
            clauses.append("started_at >= ?")
            params.append(since)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(limit)
        rows = self._conn().execute(
            f"SELECT {_RUN_COLUMNS} FROM runs {where}ORDER BY started_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [_run_from_row(row) for row in rows]

    def last_successful_run(self, job_id: str) -> RunRow | None:
        row = self._conn().execute(
            f"SELECT {_RUN_COLUMNS} FROM runs WHERE job_id = ? AND status = 'success' "
            "ORDER BY started_at DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        return _run_from_row(row) if row else None

    def reconcile_interrupted_runs(self) -> int:
        """Mark runs left ``running`` by a hard stop as interrupted."""
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE runs SET status = 'interrupted', finished_at = ?, "
                "error = COALESCE(error, 'interrupted by restart') WHERE status = 'running'",
                (now_iso(),),
            )
            return cursor.rowcount

    def prune_runs(self, job_id: str, keep: int) -> int:
        """Keep the newest ``keep`` runs of a job; drop older runs and events."""
        with self._write() as conn:
            stale = [
                row["run_id"]
                for row in conn.execute(
                    "SELECT run_id FROM runs WHERE job_id = ? "
                    "ORDER BY started_at DESC LIMIT -1 OFFSET ?",
                    (job_id, keep),
                ).fetchall()
            ]
            for run_id in stale:
                conn.execute("DELETE FROM run_events WHERE run_id = ?", (run_id,))
                conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
            return len(stale)

    def delete_runs(
        self,
        job_id: str,
        *,
        since: str | None = None,
        until: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, int]:
        """Delete the runs of a job that started in ``[since, until)``, with their events.

        A run that is still ``running`` is never deleted: the runner keeps writing its row
        and its events, and a row removed under it would leave events nothing prunes. The
        check is part of the statements, inside the same transaction, so a run that starts
        or ends meanwhile cannot slip through. Bounds are in the stored form (see
        ``instant_iso``). With ``dry_run`` nothing is written and ``matched`` and
        ``matched_events`` say what a real call would delete.
        """
        where = "job_id = ?"
        params: list[Any] = [job_id]
        if since is not None:
            where += " AND started_at >= ?"
            params.append(since)
        if until is not None:
            where += " AND started_at < ?"
            params.append(until)
        deletable = f"SELECT run_id FROM runs WHERE {where} AND status != 'running'"

        def count(conn: sqlite3.Connection) -> tuple[int, int, int]:
            runs = conn.execute(
                f"SELECT COUNT(*) FROM runs WHERE {where} AND status != 'running'", params
            ).fetchone()[0]
            events = conn.execute(
                f"SELECT COUNT(*) FROM run_events WHERE run_id IN ({deletable})", params
            ).fetchone()[0]
            running = conn.execute(
                f"SELECT COUNT(*) FROM runs WHERE {where} AND status = 'running'", params
            ).fetchone()[0]
            return int(runs), int(events), int(running)

        if dry_run:
            runs, events, running = count(self._conn())
            return {
                "matched": runs,
                "matched_events": events,
                "deleted_runs": 0,
                "deleted_events": 0,
                "skipped_running": running,
            }
        with self._write() as conn:
            runs, events, running = count(conn)
            conn.execute(f"DELETE FROM run_events WHERE run_id IN ({deletable})", params)
            conn.execute(f"DELETE FROM runs WHERE {where} AND status != 'running'", params)
        return {
            "matched": runs,
            "matched_events": events,
            "deleted_runs": runs,
            "deleted_events": events,
            "skipped_running": running,
        }

    # ── derived rights ───────────────────────────────────────────────────────

    def save_job_rights(self, job_id: str, run_id: str, rights: dict[str, Any]) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO job_rights (job_id, run_id, derived_at, rights) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(job_id) DO UPDATE SET run_id = excluded.run_id, "
                "derived_at = excluded.derived_at, rights = excluded.rights",
                (job_id, run_id, now_iso(), json.dumps(rights, sort_keys=True)),
            )

    def get_job_rights(self, job_id: str) -> dict[str, Any] | None:
        row = self._conn().execute(
            "SELECT job_id, run_id, derived_at, rights FROM job_rights WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "job_id": row["job_id"],
            "run_id": row["run_id"],
            "derived_at": row["derived_at"],
            **json.loads(row["rights"]),
        }

    # ── run events ───────────────────────────────────────────────────────────

    def add_event(
        self, run_id: str, level: str, message: str, source: str | None = None
    ) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO run_events (run_id, seq, ts, level, source, message) "
                "VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM run_events "
                "WHERE run_id = ?), ?, ?, ?, ?)",
                (run_id, run_id, now_iso(), level, source, message),
            )

    def list_events(self, run_id: str) -> list[RunEvent]:
        rows = self._conn().execute(
            "SELECT run_id, seq, ts, level, source, message FROM run_events "
            "WHERE run_id = ? ORDER BY seq",
            (run_id,),
        ).fetchall()
        return [
            RunEvent(
                run_id=row["run_id"],
                seq=row["seq"],
                ts=row["ts"],
                level=row["level"],
                source=row["source"],
                message=row["message"],
            )
            for row in rows
        ]
