"""Folders of an IMAP mailbox, read-only and incremental.

Read-only
    Folders are opened with EXAMINE (``select(readonly=True)``) and messages
    fetched with ``BODY.PEEK[]``, so not even the \\Seen flag changes. The
    session never stores, copies, moves, expunges or appends.

TLS required
    ``security: tls`` speaks TLS from the first byte (port 993), ``starttls``
    upgrades a plain connection before the login (port 143) and fails when the
    server does not offer it. Certificates and host names are verified with
    the system's trust store. There is no unencrypted mode.

Incremental by UID and UIDVALIDITY
    Each mail is cached as ``<folder>/<uidvalidity>-<uid>.eml``. A run lists
    the folder's UIDs (cheap: numbers only), fetches the bodies of the UIDs it
    has not cached yet, and drops the files of UIDs that are gone, so a deleted
    mail is deleted from the index too. A changed UIDVALIDITY invalidates every
    UID of the folder; it is then read again in full.

The cached ``.eml`` goes through the normal extraction, so attachments become
their own documents with ``expand_embedded``. The date comes from the message
headers and is written as ``document_date``; the sender is written as
``document_author`` only when the job sets ``document_metadata: [author]``, in
the form that option uses for other documents. Recipients are never written.
"""

import base64
import contextlib
import email.utils
import functools
import imaplib
import re
import socket
import ssl
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from email.parser import BytesHeaderParser
from email.policy import default as default_policy
from typing import Any, Protocol

from catalog.connect import CORRELATION_ID
from catalog.schema import ImapSource, JobConfig
from config import Settings
from extract.metadata import normalize_date
from sources.native import (
    NativeItems,
    SourceError,
    cache_root,
    encode_segment,
    has_files,
    load_manifest,
    manifest_path,
    prune_cache,
    resolve_source_secret,
    save_manifest,
    write_atomic,
    write_placeholder,
)
from sources.tunnel import Dial, EgressRefusedError, dialer_for

_MAX_AUTHOR = 200
_FETCH_BATCH = 500
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_UID_RE = re.compile(rb"UID (\d+)")
_SIZE_RE = re.compile(rb"RFC822\.SIZE (\d+)")
_DATE_RE = re.compile(rb'INTERNALDATE "([^"]+)"')
_INTERNALDATE_RE = re.compile(
    r"^\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})$"
)


class ImapSession(Protocol):
    """The read-only operations the sync needs; tests substitute a fake."""

    def select_readonly(self, folder: str) -> int:
        """Open ``folder`` with EXAMINE; return its UIDVALIDITY."""
        ...

    def search_uids(self, since: date | None) -> list[int]: ...

    def fetch_info(self, uids: Sequence[int]) -> dict[int, tuple[int, datetime | None]]:
        """Size and INTERNALDATE of each UID."""
        ...

    def fetch_message(self, uid: int) -> bytes: ...

    def fetch_header(self, uid: int) -> bytes: ...

    def logout(self) -> None: ...


SessionFactory = Callable[[ImapSource, str], ImapSession]


# ── imaplib adapter ──────────────────────────────────────────────────────────


def encode_mailbox(name: str) -> str:
    """A folder name in IMAP's modified UTF-7 (RFC 3501, 5.1.3), quoted."""
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            raw = "".join(pending).encode("utf-16-be")
            encoded = base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",")
            out.append(f"&{encoded}-")
            pending.clear()

    for char in name:
        if 0x20 <= ord(char) <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    quoted = "".join(out).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{quoted}"'


def imap_date(day: date) -> str:
    """A date in the form IMAP SEARCH expects, independent of the locale."""
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year:04d}"


def parse_fetch_info(data: Iterable[Any]) -> dict[int, tuple[int, datetime | None]]:
    """UID, RFC822.SIZE and INTERNALDATE from the untagged FETCH responses."""
    found: dict[int, tuple[int, datetime | None]] = {}
    for item in data:
        line = item[0] if isinstance(item, tuple) else item
        if not isinstance(line, bytes):
            continue
        uid = _UID_RE.search(line)
        size = _SIZE_RE.search(line)
        if uid is None or size is None:
            continue
        internal = _DATE_RE.search(line)
        when = None
        if internal is not None:
            when = parse_internaldate(internal.group(1).decode("ascii", "replace"))
        found[int(uid.group(1))] = (int(size.group(1)), when)
    return found


def parse_internaldate(value: str) -> datetime | None:
    """``17-Jul-1996 02:44:25 -0700`` as an aware datetime, independent of the locale."""
    match = _INTERNALDATE_RE.match(value)
    if match is None or match.group(2).title() not in _MONTHS:
        return None
    day, month, year, hour, minute, second, sign, off_h, off_m = match.groups()
    offset = timedelta(hours=int(off_h), minutes=int(off_m)) * (-1 if sign == "-" else 1)
    try:
        return datetime(
            int(year),
            _MONTHS.index(month.title()) + 1,
            int(day),
            int(hour),
            int(minute),
            int(second),
            tzinfo=timezone(offset),
        )
    except ValueError:
        return None


def _literal(data: Iterable[Any]) -> bytes:
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            return item[1]
    raise SourceError("the server returned no message body")


class _TunnelIMAP4(imaplib.IMAP4):
    """IMAP over a socket from ``dial`` (a tunnel of the egress proxy)."""

    def __init__(self, host: str, port: int, timeout: float, dial: Dial) -> None:
        self._dial = dial
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        return self._dial(self.host, self.port, timeout)


class _TunnelIMAP4_SSL(imaplib.IMAP4_SSL):  # noqa: N801 - mirrors imaplib's name
    """IMAP over TLS inside a tunnel; the certificate is checked against ``host``."""

    def __init__(
        self, host: str, port: int, ssl_context: ssl.SSLContext, timeout: float, dial: Dial
    ) -> None:
        self._dial = dial
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        sock = self._dial(self.host, self.port, timeout)
        context: ssl.SSLContext = self.ssl_context
        return context.wrap_socket(sock, server_hostname=self.host)


class ImaplibSession:
    """:class:`ImapSession` over the standard library's ``imaplib``."""

    def __init__(self, conn: imaplib.IMAP4) -> None:
        self._conn = conn

    @classmethod
    def connect(
        cls, source: ImapSource, password: str, dial: Dial | None = None
    ) -> "ImaplibSession":
        """Log in; through the egress proxy when ``dial`` is given (sources.tunnel)."""
        context = ssl.create_default_context()
        port = source.effective_port
        timeout = source.timeout_seconds
        try:
            conn: imaplib.IMAP4
            if source.security == "tls":
                if dial is not None:
                    conn = _TunnelIMAP4_SSL(source.host, port, context, timeout, dial)
                else:
                    conn = imaplib.IMAP4_SSL(
                        source.host, port, ssl_context=context, timeout=timeout
                    )
            else:
                if dial is not None:
                    conn = _TunnelIMAP4(source.host, port, timeout, dial)
                else:
                    conn = imaplib.IMAP4(source.host, port, timeout=timeout)
                if "STARTTLS" not in conn.capabilities:
                    conn.shutdown()
                    raise SourceError("the server does not offer STARTTLS; refusing to log in")
                conn.starttls(ssl_context=context)
            conn.login(source.user, password)
        except (SourceError, EgressRefusedError):
            raise
        except (imaplib.IMAP4.error, OSError) as exc:
            raise SourceError(f"login to {source.host}:{port} failed: {_reason(exc)}") from None
        return cls(conn)

    def _check(self, typ: str, data: Any, what: str) -> Any:
        if typ != "OK":
            first = data[0] if data else None
            detail = first.decode(errors="replace") if isinstance(first, bytes) else ""
            raise SourceError(f"{what} failed: {detail}".rstrip(": "))
        return data

    def select_readonly(self, folder: str) -> int:
        try:
            typ, data = self._conn.select(encode_mailbox(folder), readonly=True)
            self._check(typ, data, f"opening folder '{folder}'")
            _typ, validity = self._conn.response("UIDVALIDITY")
        except imaplib.IMAP4.error as exc:
            raise SourceError(f"opening folder '{folder}' failed: {_reason(exc)}") from None
        if not validity or validity[0] is None:
            raise SourceError(f"folder '{folder}' has no UIDVALIDITY")
        return int(validity[0])

    def search_uids(self, since: date | None) -> list[int]:
        criteria = ("SINCE", imap_date(since)) if since is not None else ("ALL",)
        typ, data = self._conn.uid("SEARCH", *criteria)
        self._check(typ, data, "listing mails")
        return sorted(int(uid) for uid in (data[0] or b"").split())

    def fetch_info(self, uids: Sequence[int]) -> dict[int, tuple[int, datetime | None]]:
        found: dict[int, tuple[int, datetime | None]] = {}
        for start in range(0, len(uids), _FETCH_BATCH):
            batch = ",".join(str(uid) for uid in uids[start : start + _FETCH_BATCH])
            typ, data = self._conn.uid("FETCH", batch, "(UID RFC822.SIZE INTERNALDATE)")
            self._check(typ, data, "reading mail sizes")
            found.update(parse_fetch_info(data))
        return found

    def fetch_message(self, uid: int) -> bytes:
        typ, data = self._conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
        return _literal(self._check(typ, data, f"fetching mail {uid}"))

    def fetch_header(self, uid: int) -> bytes:
        typ, data = self._conn.uid("FETCH", str(uid), "(BODY.PEEK[HEADER])")
        return _literal(self._check(typ, data, f"fetching the header of mail {uid}"))

    def logout(self) -> None:
        with contextlib.suppress(imaplib.IMAP4.error, OSError):
            self._conn.logout()


def _reason(exc: BaseException) -> str:
    text = str(exc).strip()
    return text[:200] if text else type(exc).__name__


# ── headers ──────────────────────────────────────────────────────────────────


def mail_fields(raw: bytes, folder: str, received: datetime | None) -> dict[str, str]:
    """``document_date``, ``document_author`` and ``mail_folder`` of one mail.

    The date is the one the sender wrote (``Date:``); without a readable one,
    the date the server received the mail.
    """
    headers = BytesHeaderParser(policy=default_policy).parsebytes(raw)
    fields: dict[str, str] = {"mail_folder": folder}
    when: datetime | None = None
    raw_date = headers.get("Date")
    if raw_date:
        try:
            when = email.utils.parsedate_to_datetime(str(raw_date))
        except (TypeError, ValueError):
            when = None
    when = when or received
    if when is not None:
        normalized = normalize_date(when.isoformat())
        if normalized:
            fields["document_date"] = normalized
    try:
        sender = headers.get("From")
    except (TypeError, ValueError):  # a header the parser cannot decode
        sender = None
    if sender:
        author = " ".join(str(sender).split())[:_MAX_AUTHOR]
        if author:
            fields["document_author"] = author
    return fields


# ── sync ─────────────────────────────────────────────────────────────────────


def sync_imap(
    job: JobConfig,
    source: ImapSource,
    settings: Settings,
    environ: Mapping[str, str],
    *,
    session_factory: SessionFactory | None = None,
    registry_values: Mapping[str, str] | None = None,
) -> list[str]:
    """Bring the job's cache directory up to date with the mailbox; returns warnings."""
    password = resolve_source_secret(source, "password", environ, registry_values)
    factory = session_factory or functools.partial(
        ImaplibSession.connect,
        dial=dialer_for(source.host, environ, CORRELATION_ID.get() or job.id),
    )
    session = factory(source, password)
    try:
        return _sync(session, job, source, settings)
    finally:
        session.logout()


def _sync(
    session: ImapSession, job: JobConfig, source: ImapSource, settings: Settings
) -> list[str]:
    warnings: list[str] = []
    path = manifest_path(settings, job)
    root = cache_root(settings, job)
    manifest = load_manifest(path)
    folders: dict[str, dict[str, Any]] = manifest.get("folders") or {}
    if any(entry.get("mails") for entry in folders.values()) and not has_files(root):
        warnings.append("the cache is empty; reading every folder again")
        folders = {}
    max_bytes = job.filters.max_file_bytes or settings.max_file_bytes
    since = source.since.isoformat() if source.since else None

    current: dict[str, dict[str, Any]] = {}
    for folder in source.folders:
        validity = session.select_readonly(folder)
        entry = folders.get(folder) or {}
        mails: dict[str, dict[str, Any]] = dict(entry.get("mails") or {})
        if entry and (entry.get("uidvalidity") != validity or entry.get("since") != since):
            if entry.get("uidvalidity") != validity:
                warnings.append(f"UIDVALIDITY of folder '{folder}' changed; reading it again")
            mails = {}
        on_server = session.search_uids(source.since)
        server_set = {str(uid) for uid in on_server}
        mails = {uid: mail for uid, mail in mails.items() if uid in server_set}
        missing = [
            uid
            for uid in on_server
            if str(uid) not in mails or not (root / mails[str(uid)]["rel"]).is_file()
        ]
        # A mail cached as a placeholder is fetched once it fits a raised limit.
        placeholders = [
            uid for uid in on_server if uid not in missing and mails[str(uid)].get("placeholder")
        ]
        info = session.fetch_info(missing + placeholders) if missing or placeholders else {}
        missing += [uid for uid in placeholders if info.get(uid, (0, None))[0] <= max_bytes]
        for uid in missing:
            size, received = info.get(uid, (0, None))
            rel = f"{encode_segment(folder)}/{validity}-{uid}.eml"
            mtime = received.timestamp() if received is not None else None
            too_large = size > max_bytes
            if too_large:
                header = session.fetch_header(uid)
                write_placeholder(root / rel, size)
            else:
                header = session.fetch_message(uid)
                write_atomic(root / rel, [header], mtime)
            mails[str(uid)] = {
                "rel": rel,
                "placeholder": too_large,
                **mail_fields(header, folder, received),
            }
        current[folder] = {"uidvalidity": validity, "since": since, "mails": mails}

    manifest = {"folders": current}
    keep = {mail["rel"] for entry in current.values() for mail in entry["mails"].values()}
    prune_cache(root, keep)
    save_manifest(path, manifest)
    return warnings


def imap_items(manifest: Mapping[str, Any], metadata: Sequence[str] = ()) -> NativeItems:
    """Date, folder and, when the job asks for ``author``, sender of every cached mail.

    The sender is personal data: like ``document_metadata`` for other
    documents, it reaches the payload only on request. Switching it on or off
    rewrites the field in place, without fetching or embedding again.
    """
    result = NativeItems()
    keys = [key for key in ImapSource.item_fields if key != "document_author"]
    if "author" in metadata:
        keys.append("document_author")
    for entry in (manifest.get("folders") or {}).values():
        for mail in (entry.get("mails") or {}).values():
            fields = {key: mail[key] for key in keys if key in mail}
            result.fields[str(mail["rel"])] = fields
    return result


__all__ = [
    "ImapSession",
    "ImaplibSession",
    "encode_mailbox",
    "imap_date",
    "imap_items",
    "mail_fields",
    "parse_fetch_info",
    "sync_imap",
]
