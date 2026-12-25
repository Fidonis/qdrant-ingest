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

# Copies listed per duplicated text.
_MAX_COPIES = 50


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
            conn.execute(
                "DELETE FROM document_quality WHERE job_id = ? AND source = ?", (job_id, source)
            )
            # A document that vanished and comes back is new: it is reviewed again.
            conn.execute(
                "DELETE FROM document_approvals WHERE job_id = ? AND source = ?",
                (job_id, source),
            )

    def delete_documents_for_job(self, job_id: str) -> int:
        with self._write() as conn:
            cursor = conn.execute("DELETE FROM documents WHERE job_id = ?", (job_id,))
            conn.execute("DELETE FROM document_quality WHERE job_id = ?", (job_id,))
            return cursor.rowcount

    def delete_documents_for_collection(self, collection: str) -> int:
        with self._write() as conn:
            cursor = conn.execute("DELETE FROM documents WHERE collection = ?", (collection,))
            conn.execute(
                "DELETE FROM document_quality WHERE NOT EXISTS (SELECT 1 FROM documents d "
                "WHERE d.job_id = document_quality.job_id AND d.source = document_quality.source)"
            )
            return cursor.rowcount

    # ── rows of a collection being rebuilt (engine.rebuild) ──────────────────

    def park_documents(self, collection: str) -> None:
        """Set the rows of ``collection`` aside, so a rebuild starts without any."""
        with self._write() as conn:
            conn.execute("DELETE FROM documents_parked WHERE collection = ?", (collection,))
            conn.execute(
                f"INSERT OR REPLACE INTO documents_parked ({_DOCUMENT_COLUMNS}) "
                f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE collection = ?",
                (collection,),
            )
            conn.execute("DELETE FROM documents WHERE collection = ?", (collection,))

    def unpark_documents(self, collection: str, staging: str) -> None:
        """The rebuild was given up: its rows go, the previous ones come back."""
        with self._write() as conn:
            conn.execute("DELETE FROM documents WHERE collection = ?", (staging,))
            conn.execute(
                f"INSERT OR IGNORE INTO documents ({_DOCUMENT_COLUMNS}) "
                f"SELECT {_DOCUMENT_COLUMNS} FROM documents_parked WHERE collection = ?",
                (collection,),
            )
            conn.execute("DELETE FROM documents_parked WHERE collection = ?", (collection,))

    def adopt_documents(self, collection: str, staging: str) -> None:
        """The rebuild is in place: its rows are the rows of ``collection`` now."""
        with self._write() as conn:
            conn.execute(
                "UPDATE documents SET collection = ? WHERE collection = ?", (collection, staging)
            )
            conn.execute("DELETE FROM documents_parked WHERE collection = ?", (collection,))
            conn.execute(
                "DELETE FROM document_quality WHERE NOT EXISTS (SELECT 1 FROM documents d "
                "WHERE d.job_id = document_quality.job_id AND d.source = document_quality.source)"
            )

    def parked_documents(self, job_id: str) -> list[DocumentRow]:
        rows = self._conn().execute(
            f"SELECT {_DOCUMENT_COLUMNS} FROM documents_parked WHERE job_id = ? ORDER BY source",
            (job_id,),
        ).fetchall()
        return [_document_from_row(row) for row in rows]

    def set_parked_rights(self, job_id: str, sources: list[str], rights_sha: str | None) -> None:
        with self._write() as conn:
            conn.executemany(
                "UPDATE documents_parked SET rights_sha = ? WHERE job_id = ? AND source = ?",
                [(rights_sha, job_id, source) for source in sources],
            )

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

    # ── curation: quality flags, approvals, blocks ───────────────────────────

    def set_quality(
        self, job_id: str, source: str, flags: list[str], detail: str | None, run_id: str
    ) -> None:
        """Record why a document's text looks wrong; no flags clears the record."""
        with self._write() as conn:
            if not flags:
                conn.execute(
                    "DELETE FROM document_quality WHERE job_id = ? AND source = ?",
                    (job_id, source),
                )
                return
            conn.execute(
                "INSERT OR REPLACE INTO document_quality "
                "(job_id, source, flags, detail, run_id, flagged_at) VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, source, ",".join(flags), detail, run_id, now_iso()),
            )

    def quality_of(self, job_id: str, sources: list[str]) -> dict[str, dict[str, Any]]:
        """The quality record of each of ``sources`` that has one."""
        found: dict[str, dict[str, Any]] = {}
        for start in range(0, len(sources), 500):
            batch = sources[start : start + 500]
            marks = ", ".join("?" for _ in batch)
            rows = self._conn().execute(
                "SELECT source, flags, detail, flagged_at FROM document_quality "
                f"WHERE job_id = ? AND source IN ({marks})",
                [job_id, *batch],
            ).fetchall()
            for row in rows:
                found[row["source"]] = {
                    "flags": row["flags"].split(","),
                    "detail": row["detail"],
                    "flagged_at": row["flagged_at"],
                }
        return found

    def list_quality(
        self, job_id: str, limit: int, offset: int
    ) -> tuple[int, list[dict[str, Any]]]:
        """(total, one page) of a job's flagged documents, by path."""
        total = self._conn().execute(
            "SELECT COUNT(*) FROM document_quality WHERE job_id = ?", (job_id,)
        ).fetchone()[0]
        rows = self._conn().execute(
            "SELECT q.source, q.flags, q.detail, q.flagged_at, q.run_id, d.rel_path, d.status "
            "FROM document_quality q LEFT JOIN documents d "
            "ON d.job_id = q.job_id AND d.source = q.source WHERE q.job_id = ? "
            "ORDER BY d.rel_path COLLATE NOCASE, q.source LIMIT ? OFFSET ?",
            (job_id, limit, offset),
        ).fetchall()
        return int(total), [
            {
                "source": row["source"],
                "rel_path": row["rel_path"],
                "status": row["status"],
                "flags": row["flags"].split(","),
                "detail": row["detail"],
                "flagged_at": row["flagged_at"],
                "run_id": row["run_id"],
            }
            for row in rows
        ]

    def list_duplicates(
        self, job_id: str, collection: str, limit: int, offset: int
    ) -> tuple[int, list[dict[str, Any]]]:
        """(total, one page) of the texts a job's documents share with others.

        Compared is the extracted text, so a copy under another name or in another
        format counts. Documents of other jobs in the same collection are listed as
        well: that is where a copy usually comes from.
        """
        groups = (
            "SELECT text_sha FROM documents WHERE collection = ? AND status = 'indexed' "
            "AND text_sha IS NOT NULL GROUP BY text_sha "
            "HAVING COUNT(*) > 1 AND SUM(job_id = ?) > 0"
        )
        conn = self._conn()
        total = conn.execute(
            f"SELECT COUNT(*) FROM ({groups})", (collection, job_id)
        ).fetchone()[0]
        page = conn.execute(
            f"{groups} ORDER BY COUNT(*) DESC, text_sha LIMIT ? OFFSET ?",
            (collection, job_id, limit, offset),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for group in page:
            rows = conn.execute(
                "SELECT job_id, source, rel_path, chunk_count FROM documents "
                "WHERE collection = ? AND status = 'indexed' AND text_sha = ? "
                "ORDER BY job_id, rel_path COLLATE NOCASE LIMIT ?",
                (collection, group["text_sha"], _MAX_COPIES + 1),
            ).fetchall()
            items.append(
                {
                    "text_sha256": group["text_sha"],
                    "documents": [dict(row) for row in rows[:_MAX_COPIES]],
                    "truncated": len(rows) > _MAX_COPIES,
                }
            )
        return int(total), items

    def approve_documents(self, job_id: str, sources: list[str], by: str | None) -> int:
        with self._write() as conn:
            for source in sources:
                conn.execute(
                    "INSERT OR REPLACE INTO document_approvals "
                    "(job_id, source, approved_by, approved_at) VALUES (?, ?, ?, ?)",
                    (job_id, source, by, now_iso()),
                )
        return len(sources)

    def approve_indexed(self, job_id: str) -> int:
        """Approve every document of a job that is indexed and has no decision yet.

        Run when a job reviews new documents: what was searchable before review was
        switched on stays searchable, also through a full run that forgets the state.
        """
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO document_approvals "
                "(job_id, source, approved_by, approved_at) "
                "SELECT job_id, source, NULL, ? FROM documents "
                "WHERE job_id = ? AND status = 'indexed'",
                (now_iso(), job_id),
            )
            return cursor.rowcount

    def is_approved(self, job_id: str, source: str) -> bool:
        row = self._conn().execute(
            "SELECT 1 FROM document_approvals WHERE job_id = ? AND source = ?", (job_id, source)
        ).fetchone()
        return row is not None

    def block_document(
        self, job_id: str, source: str, reason: str | None, by: str | None
    ) -> None:
        """Put a document on the block list and forget it, its embedded documents too."""
        prefix = source + "!"
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO document_blocks "
                "(job_id, source, reason, blocked_by, blocked_at) VALUES (?, ?, ?, ?, ?)",
                (job_id, source, reason, by, now_iso()),
            )
            for table in (
                "documents",
                "documents_parked",
                "document_quality",
                "document_approvals",
            ):
                conn.execute(
                    f"DELETE FROM {table} WHERE job_id = ? "
                    "AND (source = ? OR substr(source, 1, ?) = ?)",
                    (job_id, source, len(prefix), prefix),
                )

    def unblock_document(self, job_id: str, source: str) -> bool:
        with self._write() as conn:
            cursor = conn.execute(
                "DELETE FROM document_blocks WHERE job_id = ? AND source = ?", (job_id, source)
            )
            return cursor.rowcount > 0

    def sources_with_status(self, job_id: str, status: str) -> set[str]:
        rows = self._conn().execute(
            "SELECT source FROM documents WHERE job_id = ? AND status = ?", (job_id, status)
        ).fetchall()
        return {row["source"] for row in rows}

    def is_blocked(self, job_id: str, source: str) -> bool:
        row = self._conn().execute(
            "SELECT 1 FROM document_blocks WHERE job_id = ? AND source = ?", (job_id, source)
        ).fetchone()
        return row is not None

    def blocked_sources(self, job_id: str) -> set[str]:
        rows = self._conn().execute(
            "SELECT source FROM document_blocks WHERE job_id = ?", (job_id,)
        ).fetchall()
        return {row["source"] for row in rows}

    def list_blocks(self, job_id: str) -> list[dict[str, Any]]:
        rows = self._conn().execute(
            "SELECT source, reason, blocked_by, blocked_at FROM document_blocks "
            "WHERE job_id = ? ORDER BY source",
            (job_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    # ── change events: ledger and outbox ─────────────────────────────────────

    def seed_change_ledger(self, job_id: str) -> int:
        """Take the job's indexed documents into the ledger, the ones it lacks.

        Run at the start of every run while change events are on: a document that
        was indexed before they were switched on is then known, so its next change
        is announced as an update, not as an addition.
        """
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO change_ledger (job_id, source, collection, content_sha) "
                "SELECT job_id, source, collection, content_sha FROM documents "
                # The row of an expanded archive has no chunks and is no document.
                "WHERE job_id = ? AND status = 'indexed' AND chunk_count > 0",
                (job_id,),
            )
            return cursor.rowcount

    def ledger_hash(self, job_id: str, source: str) -> str | None:
        row = self._conn().execute(
            "SELECT content_sha FROM change_ledger WHERE job_id = ? AND source = ?",
            (job_id, source),
        ).fetchone()
        return str(row["content_sha"]) if row else None

    def ledger_sources(self, job_id: str) -> dict[str, str]:
        rows = self._conn().execute(
            "SELECT source, content_sha FROM change_ledger WHERE job_id = ?", (job_id,)
        ).fetchall()
        return {row["source"]: row["content_sha"] for row in rows}

    def record_change(
        self,
        event: dict[str, Any],
        ledger: tuple[str, str, str, str | None],
        now: float,
    ) -> None:
        """One change event into the outbox and the ledger moved along, together.

        ``ledger`` is (job_id, source, collection, content_sha); a None hash removes
        the document from the ledger.
        """
        job_id, source, collection, content_sha = ledger
        with self._write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO change_outbox (event_id, job_id, run_id, type, body, "
                "created_at, attempts, next_attempt_at, state) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, ?, 'pending')",
                (
                    event["id"],
                    job_id,
                    event["data"].get("run_id"),
                    event["type"],
                    json.dumps(event, separators=(",", ":"), sort_keys=True),
                    now,
                    now,
                ),
            )
            if content_sha is None:
                conn.execute(
                    "DELETE FROM change_ledger WHERE job_id = ? AND source = ?", (job_id, source)
                )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO change_ledger "
                    "(job_id, source, collection, content_sha) VALUES (?, ?, ?, ?)",
                    (job_id, source, collection, content_sha),
                )

    def due_changes(self, now: float, limit: int) -> list[dict[str, Any]]:
        rows = self._conn().execute(
            "SELECT event_id, type, body, created_at, attempts FROM change_outbox "
            "WHERE state = 'pending' AND next_attempt_at <= ? "
            "ORDER BY created_at, event_id LIMIT ?",
            (now, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def change_delivered(self, event_id: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM change_outbox WHERE event_id = ?", (event_id,))

    def change_attempted(
        self,
        event_id: str,
        *,
        state: str,
        next_attempt_at: float,
        status: int | None,
        error: str | None,
    ) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE change_outbox SET attempts = attempts + 1, state = ?, "
                "next_attempt_at = ?, last_status = ?, last_error = ? WHERE event_id = ?",
                (state, next_attempt_at, status, error, event_id),
            )

    def prune_changes(self, before: float) -> int:
        """Drop refused and expired events created before ``before``."""
        with self._write() as conn:
            cursor = conn.execute(
                "DELETE FROM change_outbox WHERE state != 'pending' AND created_at < ?",
                (before,),
            )
            return cursor.rowcount

    def change_outbox_status(self, recent: int = 20) -> dict[str, Any]:
        counts = {
            row["state"]: int(row["n"])
            for row in self._conn().execute(
                "SELECT state, COUNT(*) AS n FROM change_outbox GROUP BY state"
            ).fetchall()
        }
        oldest = self._conn().execute(
            "SELECT MIN(created_at) FROM change_outbox WHERE state = 'pending'"
        ).fetchone()[0]
        failures = self._conn().execute(
            "SELECT event_id, job_id, type, state, attempts, last_status, last_error "
            "FROM change_outbox WHERE state != 'pending' OR attempts > 0 "
            "ORDER BY next_attempt_at DESC LIMIT ?",
            (recent,),
        ).fetchall()
        return {
            "pending": counts.get("pending", 0),
            "refused": counts.get("refused", 0),
            "expired": counts.get("expired", 0),
            "oldest_pending_at": (
                datetime.fromtimestamp(oldest, tz=UTC).isoformat() if oldest else None
            ),
            "recent_failures": [dict(row) for row in failures],
        }
