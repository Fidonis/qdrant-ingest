"""Delivery of change events from the outbox: CloudEvents, signed, retried.

Each event is one ``POST <QI_EVENTS_TARGET_URL>/<type>`` with the structured
CloudEvent as body (``application/cloudevents+json``) and the Standard Webhooks
headers:

- ``webhook-id``: the event id, the same on every attempt, so the receiver
  removes repeats;
- ``webhook-timestamp``: Unix seconds of this attempt;
- ``webhook-signature``: ``v1,<base64 HMAC-SHA256>`` keyed with the decoded
  secret, over ``<id>.<timestamp>.<body>``. When the target ends in
  ``/links/<link>/events`` the target is bound in as well:
  ``<id>.<timestamp>.<link>/<type>``, a line feed, then the body.

2xx removes the event. 408, 429, 5xx and network errors are tried again with a
growing pause (honouring ``Retry-After``) until the event is older than
``QI_EVENTS_MAX_AGE``; then it expires. Any other answer, a redirect included,
refuses it. Refused and expired events stay in the outbox for a week, for
``GET /v1/outbox``; then they are pruned.
"""

import base64
import hashlib
import hmac
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from engine.changes import ChangeTarget
from state import StateStore

log = logging.getLogger("engine.delivery")

BACKOFF: tuple[float, ...] = (5, 15, 60, 300, 900)
BATCH = 50
POLL_SECONDS = 5.0
KEEP_FAILED_SECONDS = 7 * 86400
_RETRYABLE = frozenset({408, 429})


def signature(
    key: bytes, msg_id: str, timestamp: int, body: bytes, bound: str | None = None
) -> str:
    if bound is None:
        content = f"{msg_id}.{timestamp}.".encode() + body
    else:
        content = f"{msg_id}.{timestamp}.{bound}\n".encode() + body
    return "v1," + base64.b64encode(hmac.new(key, content, hashlib.sha256).digest()).decode()


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After", "").strip()
    return float(raw) if raw.isdigit() else None


class ChangeDelivery:
    """Sends due events from the outbox; one background thread, or called directly."""

    def __init__(
        self,
        target: ChangeTarget,
        state: StateStore,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._target = target
        self._state = state
        self._clock = clock
        verify: Any = target.ca_file or True
        self._client = httpx.Client(
            timeout=target.timeout,
            follow_redirects=False,
            transport=transport,
            verify=verify,
        )
        self._thread: threading.Thread | None = None

    def close(self) -> None:
        self._client.close()

    def start(self, stop: threading.Event) -> None:
        self._thread = threading.Thread(
            target=self._loop, args=(stop,), name="change-delivery", daemon=True
        )
        self._thread.start()

    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                sent = self.deliver_due()
            except Exception:  # pragma: no cover - the loop must survive anything
                log.exception("change delivery failed; trying again")
                sent = 0
            if sent < BATCH:
                stop.wait(POLL_SECONDS)

    def deliver_due(self) -> int:
        """Try every due event once; returns how many were tried."""
        now = self._clock()
        self._state.prune_changes(now - KEEP_FAILED_SECONDS)
        due = self._state.due_changes(now, BATCH)
        for event in due:
            self._deliver(event)
        return len(due)

    def _deliver(self, event: dict[str, Any]) -> None:
        event_id = str(event["event_id"])
        event_type = str(event["type"])
        body = str(event["body"]).encode("utf-8")
        now = self._clock()
        stamp = int(now)
        headers = {
            "content-type": "application/cloudevents+json",
            "webhook-id": event_id,
            "webhook-timestamp": str(stamp),
            "webhook-signature": signature(
                self._target.key, event_id, stamp, body, self._target.bound_for(event_type)
            ),
        }
        status: int | None = None
        wait: float | None = None
        try:
            response = self._client.post(
                self._target.url_for(event_type), content=body, headers=headers
            )
            status = response.status_code
            wait = _retry_after(response)
            error = None if 200 <= status < 300 else f"answered {status}"
        except httpx.HTTPError as exc:
            error = f"{type(exc).__name__}"
        if status is not None and 200 <= status < 300:
            self._state.change_delivered(event_id)
            return
        attempts = int(event["attempts"]) + 1
        retryable = status is None or status in _RETRYABLE or status >= 500
        if not retryable:
            log.warning("change event %s refused: %s", event_id, error)
            self._state.change_attempted(
                event_id, state="refused", next_attempt_at=now, status=status, error=error
            )
            return
        if now - float(event["created_at"]) >= self._target.max_age:
            log.warning("change event %s expired after %d attempts", event_id, attempts)
            self._state.change_attempted(
                event_id, state="expired", next_attempt_at=now, status=status, error=error
            )
            return
        pause = BACKOFF[min(attempts - 1, len(BACKOFF) - 1)]
        if wait is not None:
            pause = max(pause, min(wait, BACKOFF[-1]))
        self._state.change_attempted(
            event_id, state="pending", next_attempt_at=now + pause, status=status, error=error
        )
