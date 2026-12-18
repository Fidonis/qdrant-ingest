"""IMAP mailbox source, against a fake session."""

import functools
from collections.abc import Sequence
from datetime import UTC, date, datetime
from email.message import EmailMessage
from typing import Any

import pytest
from pydantic import ValidationError

from catalog.schema import ImapSource, JobConfig
from sources.imap import (
    encode_mailbox,
    imap_date,
    mail_fields,
    parse_fetch_info,
    parse_internaldate,
)
from sources.native import SourceError, sync_native

from conftest import EngineHarness
from support import make_job

PASS_ENV = "QI_SECRET_MAIL_PASS"


def _mail(subject: str, sender: str, sent: str, attachment: bytes | None = None) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "archive@example.org"
    message["Subject"] = subject
    message["Date"] = sent
    message.set_content(f"Body of {subject}")
    if attachment is not None:
        message.add_attachment(
            attachment, maintype="application", subtype="pdf", filename="offer.pdf"
        )
    return message.as_bytes()


class FakeMailbox:
    """Folders of messages keyed by UID; counts every operation."""

    def __init__(self) -> None:
        self.folders: dict[str, dict[int, bytes]] = {"INBOX": {}}
        self.validity: dict[str, int] = {"INBOX": 7}
        self.fetched: list[tuple[str, int]] = []
        self.headers_fetched: list[tuple[str, int]] = []
        self.logins: list[tuple[str, str]] = []
        self.selected: list[str] = []
        self.logged_out = 0
        self._current = ""

    def add(self, folder: str, uid: int, raw: bytes) -> None:
        self.folders.setdefault(folder, {})[uid] = raw
        self.validity.setdefault(folder, 1)

    # ImapSession

    def select_readonly(self, folder: str) -> int:
        if folder not in self.folders:
            raise SourceError(f"opening folder '{folder}' failed: NO no such mailbox")
        self.selected.append(folder)
        self._current = folder
        return self.validity[folder]

    def search_uids(self, since: date | None) -> list[int]:
        return sorted(self.folders[self._current])

    def fetch_info(self, uids: Sequence[int]) -> dict[int, tuple[int, datetime | None]]:
        received = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
        return {uid: (len(self.folders[self._current][uid]), received) for uid in uids}

    def fetch_message(self, uid: int) -> bytes:
        self.fetched.append((self._current, uid))
        return self.folders[self._current][uid]

    def fetch_header(self, uid: int) -> bytes:
        self.headers_fetched.append((self._current, uid))
        return self.folders[self._current][uid].split(b"\n\n", 1)[0] + b"\n\n"

    def logout(self) -> None:
        self.logged_out += 1


def _job(**overrides: Any) -> JobConfig:
    source = {
        "type": "imap",
        "label": "mail",
        "host": "imap.example.org",
        "user": "archive@example.org",
        "pass": "${env:" + PASS_ENV + "}",
        **overrides.pop("source", {}),
    }
    kwargs: dict[str, Any] = {"id": "mail", "source": source, "embedding": {"model": "test-model"}}
    kwargs.update(overrides)
    return JobConfig.model_validate(make_job(**kwargs))


@pytest.fixture
def mailbox() -> FakeMailbox:
    box = FakeMailbox()
    box.add("INBOX", 1, _mail("Offer", "Anna Example <anna@example.org>",
                              "Tue, 01 Dec 2026 10:15:00 +0100", attachment=b"%PDF-1.4 offer"))
    box.add("INBOX", 2, _mail("Invoice", "billing@example.com", "Wed, 02 Dec 2026 08:00:00 +0000"))
    return box


@pytest.fixture
def wired(engine: EngineHarness, mailbox: FakeMailbox) -> EngineHarness:
    def factory(source: ImapSource, password: str) -> FakeMailbox:
        mailbox.logins.append((source.user, password))
        return mailbox

    engine.runner._sync = functools.partial(  # type: ignore[method-assign]
        _sync, environ={PASS_ENV: "s3cret"}, factory=factory
    )
    engine.tika.default_elements = [
        {"X-TIKA:content": "mail body " * 10, "Content-Type": "message/rfc822"},
        {"X-TIKA:content": "attachment text " * 10, "resourceName": "/offer.pdf"},
    ]
    return engine


def _sync(job: JobConfig, settings: Any, *, environ: dict[str, str], factory: Any) -> Any:
    return sync_native(job, settings, environ, session_factory=factory)


def _containers(engine: EngineHarness) -> dict[str, dict[str, Any]]:
    return {
        payload["rel_path"]: payload
        for payload in engine.payloads()
        if payload["chunk_index"] == 0 and "!" not in payload["rel_path"]
    }


# ── schema ───────────────────────────────────────────────────────────────────


def test_the_port_follows_the_security_mode() -> None:
    assert _job().source.effective_port == 993  # type: ignore[union-attr]
    starttls = _job(source={"security": "starttls"})
    assert starttls.source.effective_port == 143  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"source": {"security": "none"}}, "security"),
        ({"source": {"pass": "plaintext"}}, "literal credential"),
        ({"source": {"folders": []}}, "folders"),
        ({"source": {"folders": ["INBOX", "INBOX"]}}, "twice"),
        ({"filters": {"include": ["*.eml"]}}, "not filters"),
        ({"target": {"collection": "c", "extra_payload": {"document_author": "x"}}}, "override"),
    ],
)
def test_invalid_imap_jobs_are_rejected(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _job(**overrides)


# ── protocol helpers ─────────────────────────────────────────────────────────


def test_folder_names_are_quoted_in_modified_utf7() -> None:
    assert encode_mailbox("INBOX") == '"INBOX"'
    assert encode_mailbox("Entwürfe") == '"Entw&APw-rfe"'
    assert encode_mailbox('A&B "x"') == '"A&-B \\"x\\""'


def test_search_dates_do_not_depend_on_the_locale() -> None:
    assert imap_date(date(2026, 3, 4)) == "04-Mar-2026"
    assert parse_internaldate("17-Jul-1996 02:44:25 -0700") == datetime(
        1996, 7, 17, 9, 44, 25, tzinfo=UTC
    )
    assert parse_internaldate("garbage") is None


def test_fetch_responses_are_parsed() -> None:
    data = [
        b'1 (UID 41 RFC822.SIZE 2048 INTERNALDATE " 1-Dec-2026 09:00:00 +0100")',
        b"2 (UID 42 RFC822.SIZE 10)",
        b")",
    ]
    info = parse_fetch_info(data)
    assert info[41] == (2048, datetime(2026, 12, 1, 8, 0, tzinfo=UTC))
    assert info[42] == (10, None)


def test_sender_and_date_come_from_the_headers() -> None:
    raw = _mail("x", "Anna   Example <anna@example.org>", "Tue, 01 Dec 2026 10:15:00 +0100")
    fields = mail_fields(raw, "INBOX", None)
    assert fields == {
        "mail_folder": "INBOX",
        "document_date": "2026-12-01T09:15:00Z",
        "document_author": "Anna Example <anna@example.org>",
    }
    received = datetime(2026, 12, 5, tzinfo=UTC)
    no_date = mail_fields(b"From: a@example.org\n\nbody", "Sent", received)
    assert no_date["document_date"] == "2026-12-05T00:00:00Z"


# ── runs ─────────────────────────────────────────────────────────────────────


def test_a_folder_is_indexed_with_attachments_sender_and_date(
    wired: EngineHarness, mailbox: FakeMailbox
) -> None:
    job = _job(expand_embedded=True, document_metadata=["author"])
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert mailbox.logins == [("archive@example.org", "s3cret")]
    assert mailbox.logged_out == 1

    sources = {payload["source"] for payload in wired.payloads()}
    assert "imap://mail/INBOX/7-1.eml" in sources
    assert "imap://mail/INBOX/7-1.eml!offer.pdf" in sources
    offer = _containers(wired)["INBOX/7-1.eml"]
    assert offer["document_author"] == "Anna Example <anna@example.org>"
    assert offer["document_date"] == "2026-12-01T09:15:00Z"
    assert offer["mail_folder"] == "INBOX"
    # The attachment belongs to the mail and carries its sender and date.
    attachment = next(p for p in wired.payloads() if p["source"].endswith("!offer.pdf"))
    assert attachment["document_author"] == offer["document_author"]


def test_without_the_option_no_sender_is_stored(
    wired: EngineHarness, mailbox: FakeMailbox
) -> None:
    run = wired.runner.run_job(_job(expand_embedded=True), "manual_rest")
    assert run.status == "success", run.error
    payloads = wired.payloads()
    assert payloads
    assert all("document_author" not in payload for payload in payloads)
    assert all(
        "anna@example.org" not in str(value)
        for payload in payloads
        for key, value in payload.items()
        if key != "text"
    )
    assert _containers(wired)["INBOX/7-1.eml"]["document_date"] == "2026-12-01T09:15:00Z"

    # Asking for it later adds the sender in place, without embedding again.
    embedded = len(wired.embeddings.texts_embedded)
    run = wired.runner.run_job(
        _job(expand_embedded=True, document_metadata=["author"]), "manual_rest"
    )
    assert run.status == "success", run.error
    assert len(wired.embeddings.texts_embedded) == embedded
    assert len(mailbox.fetched) == 2
    assert _containers(wired)["INBOX/7-1.eml"]["document_author"].startswith("Anna Example")

    # And switching it off removes it again.
    assert wired.runner.run_job(_job(expand_embedded=True), "manual_rest").status == "success"
    assert all("document_author" not in payload for payload in wired.payloads())


def test_a_second_run_fetches_only_new_mails(
    wired: EngineHarness, mailbox: FakeMailbox
) -> None:
    job = _job()
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    assert sorted(mailbox.fetched) == [("INBOX", 1), ("INBOX", 2)]

    mailbox.add("INBOX", 3, _mail("Reply", "anna@example.org", "Thu, 03 Dec 2026 12:00:00 +0000"))
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert mailbox.fetched[2:] == [("INBOX", 3)]
    assert run.docs_indexed == 1
    assert run.docs_unchanged == 2


def test_an_expunged_mail_is_deleted_from_the_index(
    wired: EngineHarness, mailbox: FakeMailbox
) -> None:
    job = _job(safety={"max_delete_ratio": 1.0})
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    del mailbox.folders["INBOX"][2]
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert run.docs_deleted == 1
    assert set(_containers(wired)) == {"INBOX/7-1.eml"}


def test_a_changed_uidvalidity_reads_the_folder_again(
    wired: EngineHarness, mailbox: FakeMailbox
) -> None:
    job = _job(safety={"max_delete_ratio": 1.0})
    assert wired.runner.run_job(job, "manual_rest").status == "success"
    mailbox.validity["INBOX"] = 8
    run = wired.runner.run_job(job, "manual_rest")
    assert run.status == "success", run.error
    assert len(mailbox.fetched) == 4
    assert set(_containers(wired)) == {"INBOX/8-1.eml", "INBOX/8-2.eml"}
    assert "UIDVALIDITY" in (run.sync_stderr_tail or "")


def test_folder_names_with_separators_are_encoded(
    wired: EngineHarness, mailbox: FakeMailbox
) -> None:
    mailbox.add("Kunden/A!B", 5, _mail("x", "c@example.org", "Thu, 03 Dec 2026 12:00:00 +0000"))
    run = wired.runner.run_job(_job(source={"folders": ["Kunden/A!B"]}), "manual_rest")
    assert run.status == "success", run.error
    assert set(_containers(wired)) == {"Kunden%2FA%21B/1-5.eml"}
    assert _containers(wired)["Kunden%2FA%21B/1-5.eml"]["mail_folder"] == "Kunden/A!B"


def test_a_mail_above_the_size_limit_is_skipped_without_its_body(
    wired: EngineHarness, mailbox: FakeMailbox
) -> None:
    run = wired.runner.run_job(_job(filters={"max_file_bytes": 10}), "manual_rest")
    assert run.status == "success", run.error
    assert mailbox.fetched == []
    assert len(mailbox.headers_fetched) == 2
    for uid in (1, 2):
        row = wired.state.get_document("mail", f"imap://mail/INBOX/7-{uid}.eml")
        assert row is not None and row.status == "skipped_too_large"


def test_a_skipped_mail_is_fetched_once_the_limit_is_raised(
    wired: EngineHarness, mailbox: FakeMailbox
) -> None:
    assert wired.runner.run_job(_job(filters={"max_file_bytes": 10}), "manual_rest").status == (
        "success"
    )
    run = wired.runner.run_job(_job(), "manual_rest")
    assert run.status == "success", run.error
    assert sorted(mailbox.fetched) == [("INBOX", 1), ("INBOX", 2)]
    assert run.docs_indexed == 2
    payload = _containers(wired)["INBOX/7-2.eml"]
    assert "placeholder" not in payload


def test_a_missing_folder_fails_the_run(wired: EngineHarness) -> None:
    run = wired.runner.run_job(_job(source={"folders": ["Nope"]}), "manual_rest")
    assert run.status == "failed"
    assert "no such mailbox" in (run.sync_stderr_tail or "")
