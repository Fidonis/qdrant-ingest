"""Change events: which documents became, changed or stopped being searchable.

A run records one event per document change into an outbox in the state
database, right after the change is committed; engine.delivery sends them. Three
types, each version 1 of its payload:

- ``document.added``   the document is indexed and was not before,
- ``document.updated`` it was re-indexed with other content (another file hash),
- ``document.removed`` its points were deleted.

Events carry identifiers only: the job, the collection, an opaque document id,
the content hash and the run. No title, no text, no author, no path or file
name. The document id is the point id of the document's first chunk; a consumer
fetches that point with its own rights and reads what it needs from there.

What does not change what is searchable emits nothing: a touched file, a file
whose text stayed the same, a rights update, a full re-index of unchanged
content, a dry run, a document waiting for review.
"""

import base64
import binascii
import hashlib
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from catalog.schema import JobConfig
from config import Settings
from state import StateStore
from store import point_id

log = logging.getLogger("engine.changes")

ChangeType = Literal["document.added", "document.updated", "document.removed"]
CHANGE_TYPES: tuple[ChangeType, ...] = (
    "document.added",
    "document.updated",
    "document.removed",
)
MIN_SECRET_BYTES = 32
# A receiver that serves several senders under one secret binds the target of a
# delivery into the signature; its address ends in /links/<link>/events.
_LINK_PATH = re.compile(r"/links/(?P<link>[a-z][a-z0-9-]{0,62})/events/?\Z")
DEFAULT_SOURCE = "urn:qdrant-ingest"


class ChangeConfigError(ValueError):
    """The change event settings are set but cannot be used."""


class ChangeTarget:
    """Where events go and how they are signed; built from the settings."""

    def __init__(self, settings: Settings) -> None:
        url = settings.events_target_url.strip()
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ChangeConfigError("QI_EVENTS_TARGET_URL must be an http or https address")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ChangeConfigError("QI_EVENTS_TARGET_URL takes no user, query or fragment")
        secret = settings.events_secret.strip()
        if not secret:
            raise ChangeConfigError("QI_EVENTS_SECRET is not set")
        try:
            key = base64.b64decode(secret, validate=True)
        except (binascii.Error, ValueError):
            raise ChangeConfigError("QI_EVENTS_SECRET is not base64") from None
        if len(key) < MIN_SECRET_BYTES:
            raise ChangeConfigError(
                f"QI_EVENTS_SECRET must decode to at least {MIN_SECRET_BYTES} bytes"
            )
        self.base_url = url.rstrip("/")
        self.key = key
        found = _LINK_PATH.search(parts.path)
        self.link: str | None = found["link"] if found else None
        self.source = settings.events_source.strip() or (
            f"urn:papaia:addon:{self.link}" if self.link else DEFAULT_SOURCE
        )
        self.ca_file = settings.events_ca_file or None
        self.timeout = settings.events_timeout
        self.max_age = settings.events_max_age

    def url_for(self, event_type: str) -> str:
        return f"{self.base_url}/{event_type}"

    def bound_for(self, event_type: str) -> str | None:
        """The target signed into a delivery to a /links/<link>/events address."""
        return f"{self.link}/{event_type}" if self.link else None


def load_target(settings: Settings) -> tuple[ChangeTarget | None, str | None]:
    """(target, problem): no target and no problem while events are not configured."""
    if not settings.events_target_url.strip():
        return None, None
    try:
        return ChangeTarget(settings), None
    except ChangeConfigError as exc:
        return None, str(exc)


def _event_id(event_type: str, run_id: str | None, source: str) -> str:
    """Stable for one change, so a repeat is recognised by the receiver."""
    scope = run_id or f"api-{uuid.uuid4()}"
    digest = hashlib.sha256(f"{scope}|{event_type}|{source}".encode()).hexdigest()
    return f"{event_type.rsplit('.', 1)[-1]}-{digest[:32]}"


def document_id(job_id: str, source: str) -> str:
    """The opaque id an event names a document by: the point id of its first chunk.

    Stable as long as the document keeps its ``source``, and resolvable by anyone
    who may read the collection: the point carries ``source``, ``title`` and the
    rest of the payload, and every chunk of the document shares that ``source``.
    """
    return point_id(job_id, source, 0)


def cloud_event(
    target: ChangeTarget,
    event_type: ChangeType,
    *,
    job: JobConfig,
    source: str,
    content_sha: str | None,
    run_id: str | None,
    now: float,
) -> dict[str, Any]:
    moment = datetime.fromtimestamp(now, tz=UTC)
    return {
        "specversion": "1.0",
        "id": _event_id(event_type, run_id, source),
        "source": target.source,
        "type": event_type,
        "subject": document_id(job.id, source),
        "time": moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z",
        "datacontenttype": "application/json",
        "data": {
            "job": job.id,
            "collection": job.target.collection,
            "document_id": document_id(job.id, source),
            "content_sha256": content_sha,
            "run_id": run_id,
        },
    }


class ChangeRecorder:
    """Writes change events of runs and of the block list into the outbox."""

    def __init__(
        self,
        settings: Settings,
        state: StateStore,
        clock: Any = time.time,
    ) -> None:
        self._state = state
        self._clock = clock
        self.target, self.problem = load_target(settings)
        if self.problem:
            log.error("change events are off: %s", self.problem)
        # Sources a full run indexed, per run id: what its sweep did not remove.
        self._indexed: dict[str, set[str]] = {}
        # Runs whose points are not searchable yet: announced by reconcile().
        self._held: set[str] = set()

    @property
    def enabled(self) -> bool:
        return self.target is not None

    def begin(self, job: JobConfig, run_id: str, *, full: bool) -> None:
        if not self.enabled:
            return
        self._state.seed_change_ledger(job.id)
        if full:
            self._indexed[run_id] = set()

    def hold(self, run_id: str) -> None:
        """Announce nothing of this run until ``reconcile``: it writes elsewhere."""
        self._held.add(run_id)

    def reconcile(self, job: JobConfig, run_id: str) -> None:
        """Announce what differs between the last announcements and the state."""
        self._held.discard(run_id)
        if not self.enabled:
            return
        indexed = {
            row.source: row.content_sha
            for row in self._state.list_documents(job.id)
            # The row of an expanded archive has no chunks and is no document.
            if row.status == "indexed" and row.chunk_count > 0
        }
        for source, content_sha in indexed.items():
            self.indexed(job, run_id, source, content_sha)
        for source in sorted(self._state.ledger_sources(job.id).keys() - indexed.keys()):
            self.removed(job, run_id, source)

    def indexed(self, job: JobConfig, run_id: str, source: str, content_sha: str) -> None:
        if not self.enabled or run_id in self._held:
            return
        if run_id in self._indexed:
            self._indexed[run_id].add(source)
        previous = self._state.ledger_hash(job.id, source)
        if previous == content_sha:
            return
        kind: ChangeType = "document.added" if previous is None else "document.updated"
        self._record(job, kind, source, content_sha, run_id)

    def removed(self, job: JobConfig, run_id: str | None, source: str) -> None:
        """A document's points were deleted; announced when it had been announced."""
        if not self.enabled or run_id in self._held:
            return
        previous = self._state.ledger_hash(job.id, source)
        if previous is None:
            return
        self._record(job, "document.removed", source, previous, run_id)

    def swept(self, job: JobConfig, run_id: str) -> None:
        """After the sweep of a full run: what it did not index again is gone."""
        if not self.enabled:
            return
        kept = self._indexed.pop(run_id, set())
        for source in sorted(set(self._state.ledger_sources(job.id)) - kept):
            self.removed(job, run_id, source)

    def forget(self, run_id: str) -> None:
        self._indexed.pop(run_id, None)
        self._held.discard(run_id)

    def _record(
        self,
        job: JobConfig,
        kind: ChangeType,
        source: str,
        content_sha: str | None,
        run_id: str | None,
    ) -> None:
        assert self.target is not None
        now = self._clock()
        event = cloud_event(
            self.target,
            kind,
            job=job,
            source=source,
            content_sha=content_sha,
            run_id=run_id,
            now=now,
        )
        ledger_hash = None if kind == "document.removed" else content_sha
        self._state.record_change(
            event, (job.id, source, job.target.collection, ledger_hash), now
        )
