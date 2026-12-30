"""docling-serve client: submit, poll, result, retries and terminal errors."""

from pathlib import Path

import httpx
import pytest

from extract import DoclingClient, DoclingError
from extract.docling import ocr_language_tags

from fakes.docling import FakeDocling


@pytest.fixture
def sample(tmp_path: Path) -> Path:
    path = tmp_path / "offer.pdf"
    path.write_bytes(b"%PDF-sample")
    return path


def _client(fake: FakeDocling, **kwargs: object) -> DoclingClient:
    return DoclingClient(
        "http://docling.test",
        transport=fake.transport(),
        sleep=lambda _delay: None,
        **kwargs,  # type: ignore[arg-type]
    )


def test_converts_to_markdown(sample: Path) -> None:
    fake = FakeDocling()
    fake.markdown["offer.pdf"] = "# Offer\n\n| item | price |\n|---|---|\n| A | 10 |"
    result = _client(fake).convert(sample)
    assert result.text.startswith("# Offer")
    assert "| A | 10 |" in result.text
    assert result.media_type == "application/pdf"
    assert fake.submitted == ["offer.pdf"]


def test_sends_markdown_options_and_ocr_languages(sample: Path) -> None:
    fake = FakeDocling()
    _client(fake, ocr_languages="de, en").convert(sample)
    body = fake.form_fields()
    for name, value in (
        ("to_formats", "md"),
        ("image_export_mode", "placeholder"),
        ("md_compact_tables", "true"),
        ("do_ocr", "true"),
    ):
        assert f'name="{name}"\r\n\r\n{value}' in body
    assert body.count('name="ocr_lang"') == 2


def test_polls_until_the_task_succeeds(sample: Path) -> None:
    fake = FakeDocling()
    fake.poll_statuses = ["pending", "started", "started"]
    result = _client(fake).convert(sample)
    assert result.text
    polls = [r for r in fake.requests if r.url.path.startswith("/v1/status/poll/")]
    assert len(polls) == 4
    assert polls[0].url.params["wait"] == "5.0"


def test_sends_the_api_key(sample: Path) -> None:
    fake = FakeDocling()
    fake.api_key = "secret"
    assert _client(fake, api_key="secret").convert(sample).text


def test_wrong_api_key_is_not_terminal(sample: Path) -> None:
    fake = FakeDocling()
    fake.api_key = "secret"
    with pytest.raises(DoclingError) as excinfo:
        _client(fake, api_key="other").convert(sample)
    assert not excinfo.value.terminal


def test_task_failure_is_terminal(sample: Path) -> None:
    fake = FakeDocling()
    fake.task_failure = "damaged file"
    with pytest.raises(DoclingError) as excinfo:
        _client(fake).convert(sample)
    assert excinfo.value.terminal
    assert "damaged file" in str(excinfo.value)


def test_failed_result_status_is_terminal(sample: Path) -> None:
    fake = FakeDocling()
    fake.result_status = "failure"
    with pytest.raises(DoclingError) as excinfo:
        _client(fake).convert(sample)
    assert excinfo.value.terminal


def test_partial_success_is_used(sample: Path) -> None:
    fake = FakeDocling()
    fake.result_status = "partial_success"
    result = _client(fake).convert(sample)
    assert result.text
    # Used, but not silently: the quality check flags the document as partial.
    assert result.exceptions == ["docling converted only a part of the document"]


def test_submit_retries_5xx_then_succeeds(sample: Path) -> None:
    fake = FakeDocling()
    fake.submit_status_queue = [503, 500]
    assert _client(fake).convert(sample).text
    assert fake.submitted == ["offer.pdf"]


def test_submit_5xx_exhausts_retries(sample: Path) -> None:
    fake = FakeDocling()
    fake.submit_status_queue = [500, 500, 500]
    with pytest.raises(DoclingError) as excinfo:
        _client(fake).convert(sample)
    assert not excinfo.value.terminal


def test_rejected_file_is_terminal(sample: Path) -> None:
    fake = FakeDocling()
    fake.submit_status_queue = [415]
    with pytest.raises(DoclingError) as excinfo:
        _client(fake).convert(sample)
    assert excinfo.value.terminal


def test_gives_up_after_the_timeout(sample: Path) -> None:
    fake = FakeDocling()
    fake.poll_statuses = ["started"] * 50
    clock = iter(float(second) for second in range(0, 10_000, 100))
    client = DoclingClient(
        "http://docling.test",
        timeout=300.0,
        transport=fake.transport(),
        sleep=lambda _delay: None,
        monotonic=lambda: next(clock),
    )
    with pytest.raises(DoclingError) as excinfo:
        client.convert(sample)
    assert not excinfo.value.terminal
    assert "300" in str(excinfo.value)


def test_ping() -> None:
    fake = FakeDocling()
    assert _client(fake).ping()


def test_ocr_language_tags() -> None:
    assert ocr_language_tags(" de, en ,,") == ["de", "en"]
    assert ocr_language_tags("") == []


def test_clear_stale_results() -> None:
    fake = FakeDocling()
    assert _client(fake).clear_stale_results(960.0)
    assert fake.cleared == [960.0]


def test_clear_stale_results_never_raises() -> None:
    def broken(_request: object) -> None:
        raise httpx.ConnectError("down")

    client = DoclingClient("http://docling.test", transport=httpx.MockTransport(broken))
    assert client.clear_stale_results(60.0) is False
