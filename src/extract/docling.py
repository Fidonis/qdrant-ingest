"""Client for docling-serve's asynchronous file conversion.

docling-serve turns PDF, office files, HTML and images into a structured
document: reading order, heading levels and tables survive as markdown, where
Tika returns flat text. Only the conversion is used. The ingester chunks the
markdown itself, so the chunker of docling-serve, which loads a tokenizer from
the network, is never involved.

The asynchronous endpoints are used because a large PDF on a CPU-only host
takes longer than the synchronous wait of the server (120 s by default):

1. ``POST /v1/convert/file/async`` with the file as multipart form data,
2. ``GET /v1/status/poll/{task_id}?wait=<s>`` until success or failure,
3. ``GET /v1/result/{task_id}`` for the converted document.

The request body is streamed from disk, like the Tika upload.
"""

import mimetypes
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from extract.tika import ExtractionResult

_RETRY_DELAYS = (1.0, 3.0)  # two retries on 429 / 5xx / connect errors
_USABLE = frozenset({"success", "partial_success"})


class DoclingError(Exception):
    """Conversion failed. ``terminal`` means retrying cannot help until the
    file itself changes (unsupported, damaged, rejected)."""

    def __init__(self, message: str, *, terminal: bool) -> None:
        super().__init__(message)
        self.terminal = terminal


def ocr_language_tags(value: str) -> list[str]:
    """``de,en`` → ``["de", "en"]``; blanks and empty entries are dropped."""
    return [tag.strip() for tag in value.split(",") if tag.strip()]


class DoclingClient:
    """Synchronous docling-serve client: submit, poll, fetch."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        timeout: float = 900.0,
        poll_wait: float = 5.0,
        connect_timeout: float = 5.0,
        ocr_languages: str = "de,en",
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        headers = {"Accept": "application/json"}
        if api_key:
            headers["X-Api-Key"] = api_key
        # Every single request is short (the poll waits server-side for at most
        # poll_wait); `timeout` bounds the whole conversion of one document.
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(max(60.0, poll_wait + 30.0), connect=connect_timeout),
            transport=transport,
        )
        self._timeout = timeout
        self._poll_wait = max(0.0, poll_wait)
        self._ocr_languages = ocr_language_tags(ocr_languages)
        self._sleep = sleep
        self._monotonic = monotonic

    def close(self) -> None:
        self._client.close()

    def ping(self) -> bool:
        """Reachability probe for /health dependency reporting."""
        try:
            return self._client.get("/health").status_code < 500
        except httpx.HTTPError:
            return False

    # ── conversion ───────────────────────────────────────────────────────────

    def _form(self) -> list[tuple[str, str]]:
        form = [
            ("to_formats", "md"),
            # Pictures become a placeholder: their pixels carry nothing a text
            # embedding could use, and embedding them would bloat every chunk.
            ("image_export_mode", "placeholder"),
            ("include_images", "false"),
            ("md_compact_tables", "true"),
            ("do_ocr", "true"),
            ("abort_on_error", "false"),
            ("document_timeout", str(self._timeout)),
        ]
        form.extend(("ocr_lang", tag) for tag in self._ocr_languages)
        return form

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One request with bounded retries on 429, 5xx and connect errors.
        A 4xx other than 429 is terminal; the caller decides about 404."""
        last_error: Exception | None = None
        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                response = self._client.request(method, url, **kwargs)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < len(_RETRY_DELAYS):
                    self._sleep(_RETRY_DELAYS[attempt])
                    continue
                raise DoclingError(f"docling unreachable: {exc}", terminal=False) from exc
            if response.status_code == 429 or response.status_code >= 500:
                last_error = httpx.HTTPStatusError(
                    f"docling returned {response.status_code}",
                    request=response.request,
                    response=response,
                )
                if attempt < len(_RETRY_DELAYS):
                    self._sleep(_RETRY_DELAYS[attempt])
                    continue
                raise DoclingError(
                    f"docling kept failing with {response.status_code}", terminal=False
                ) from last_error
            return response
        raise DoclingError(f"docling unreachable: {last_error}", terminal=False)  # pragma: no cover

    def _submit(self, path: Path, filename: str) -> str:
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        # The upload is re-opened per attempt: a retried request must send the
        # whole file again, not the rest of a consumed stream.
        last: httpx.Response | None = None
        for attempt in range(len(_RETRY_DELAYS) + 1):
            with path.open("rb") as body:
                try:
                    last = self._client.post(
                        "/v1/convert/file/async",
                        data=_group(self._form()),
                        files={"files": (filename, body, content_type)},
                    )
                except httpx.HTTPError as exc:
                    if attempt < len(_RETRY_DELAYS):
                        self._sleep(_RETRY_DELAYS[attempt])
                        continue
                    raise DoclingError(f"docling unreachable: {exc}", terminal=False) from exc
            if last.status_code == 429 or last.status_code >= 500:
                if attempt < len(_RETRY_DELAYS):
                    self._sleep(_RETRY_DELAYS[attempt])
                    continue
                raise DoclingError(
                    f"docling kept failing with {last.status_code}", terminal=False
                )
            break
        assert last is not None
        if last.status_code in (401, 403):
            raise DoclingError(
                f"docling refused the api key ({last.status_code})", terminal=False
            )
        if 400 <= last.status_code < 500:
            raise DoclingError(
                f"docling rejected the file with {last.status_code}", terminal=True
            )
        task_id = _json(last).get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise DoclingError("docling returned no task id", terminal=False)
        return task_id

    def _wait(self, task_id: str) -> None:
        deadline = self._monotonic() + self._timeout
        while True:
            response = self._request(
                "GET", f"/v1/status/poll/{task_id}", params={"wait": self._poll_wait}
            )
            if response.status_code == 404:
                raise DoclingError("docling lost the conversion task", terminal=False)
            if response.status_code >= 400:
                raise DoclingError(
                    f"docling status poll failed with {response.status_code}", terminal=False
                )
            task = _json(response)
            status = task.get("task_status")
            if status == "success":
                return
            if status == "failure":
                message = task.get("error_message") or "conversion failed"
                raise DoclingError(f"docling could not convert the file: {message}", terminal=True)
            if status not in ("pending", "started"):
                raise DoclingError(f"docling reported an unknown status: {status}", terminal=False)
            if self._monotonic() >= deadline:
                raise DoclingError(
                    f"docling did not finish within {self._timeout:.0f} s", terminal=False
                )
            if self._poll_wait <= 0:
                self._sleep(1.0)

    def _result(self, task_id: str) -> tuple[str, list[str]]:
        """The markdown, and what docling-serve could not convert."""
        response = self._request("GET", f"/v1/result/{task_id}")
        if response.status_code >= 400:
            raise DoclingError(
                f"docling result fetch failed with {response.status_code}", terminal=False
            )
        payload = _json(response)
        status = payload.get("status")
        if status not in _USABLE:
            errors = payload.get("errors") or []
            detail = f": {errors[0]}" if errors else ""
            raise DoclingError(
                f"docling conversion ended with status {status}{detail}", terminal=True
            )
        document = payload.get("document")
        if not isinstance(document, dict):
            raise DoclingError("docling returned no document", terminal=False)
        markdown = document.get("md_content")
        problems: list[str] = []
        if status == "partial_success":
            errors = payload.get("errors") or []
            problems = [f"docling: {error}" for error in errors] or [
                "docling converted only a part of the document"
            ]
        return (markdown if isinstance(markdown, str) else ""), problems

    def clear_stale_results(self, older_than: float) -> bool:
        """Ask docling-serve to drop results older than ``older_than`` seconds.

        docling-serve removes a result shortly after it was fetched. A task the
        client gave up on (timeout, aborted run) is never fetched, and its
        converted text would stay in the server's memory until a restart. The
        runner calls this after every run that used docling. Best effort: a
        failure is reported as ``False`` and never raised.
        """
        try:
            response = self._client.get(
                "/v1/clear/results", params={"older_then": max(1.0, older_than)}
            )
        except httpx.HTTPError:
            return False
        return response.status_code < 400

    def convert(self, path: Path, filename: str | None = None) -> ExtractionResult:
        """Convert one file to markdown. Raises DoclingError."""
        name = filename or path.name
        task_id = self._submit(path, name)
        self._wait(task_id)
        markdown, problems = self._result(task_id)
        return ExtractionResult(
            text=markdown.strip(),
            media_type=mimetypes.guess_type(name)[0],
            title=None,
            pages=None,
            exceptions=problems,
        )


def _group(form: list[tuple[str, str]]) -> dict[str, str | list[str]]:
    """httpx sends a list value as repeated form fields (``ocr_lang`` twice)."""
    grouped: dict[str, str | list[str]] = {}
    for key, value in form:
        if key in grouped:
            existing = grouped[key]
            grouped[key] = [*existing, value] if isinstance(existing, list) else [existing, value]
        else:
            grouped[key] = value
    return grouped


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise DoclingError("docling returned invalid JSON", terminal=False) from exc
    if not isinstance(payload, dict):
        raise DoclingError("docling returned a malformed response", terminal=False)
    return payload
