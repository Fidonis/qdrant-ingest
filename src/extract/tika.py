"""Client for Apache Tika's ``PUT /rmeta/text`` (and ``/rmeta/xml`` for PDFs).

/rmeta/text (not /tika) because the JSON envelope carries what plain text
cannot: the detected Content-Type (routing key for unknown extensions),
``dc:title``, per-embedded-document elements for containers and mail, and the
exception keys — the only way to tell a partially failed parse from a
genuinely empty document (/tika returns 200 with an empty body for both).

Tika 4.0 moved every key Tika asserts itself under the ``tk:`` prefix
(``X-TIKA:content`` became ``tk:content``, ``resourceName`` became
``tk:resource-name``, …). Both spellings are read, so the client works against
a 3.x and a 4.x server and the two can be upgraded independently.

The request body is streamed; a large PDF must never be read into the
ingester's heap.

A PDF is requested as ``/rmeta/xml`` instead: the same parse as XHTML, whose
page divisions give the page each part of the text comes from. The text read
from it is the text ``/rmeta/text`` returns (see extract.xhtml).
"""

import logging
import math
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from extract.xhtml import strip_with_pages, xhtml_text

log = logging.getLogger("extract.tika")

_RETRY_DELAYS = (0.5, 1.0)  # two retries with backoff on 429 / 5xx / connect errors
# Upper bound for a server-sent Retry-After, so one busy or recovering server
# cannot stall a run for long on a single document.
_MAX_RETRY_AFTER = 30.0

# 4.x spelling first, 3.x second.
_CONTENT_KEYS = ("tk:content", "X-TIKA:content")
_EXCEPTION_PREFIXES = ("tk:exception:", "X-TIKA:EXCEPTION")
_EMBEDDED_NAME_KEYS = (
    "tk:resource-name",
    "resourceName",
    "tk:embedded-resource-path",
    "X-TIKA:embedded_resource_path",
)


class TikaError(Exception):
    """Extraction failed. ``terminal`` means retrying cannot help until the
    file itself changes (unsupported, encrypted, malformed)."""

    def __init__(self, message: str, *, terminal: bool) -> None:
        super().__init__(message)
        self.terminal = terminal


@dataclass
class EmbeddedDocument:
    name: str
    text: str
    media_type: str | None


@dataclass
class ExtractionResult:
    text: str
    media_type: str | None
    title: str | None
    pages: int | None
    exceptions: list[str] = field(default_factory=list)
    embedded: list[EmbeddedDocument] = field(default_factory=list)
    # The container's metadata without its text, for the document properties.
    metadata: dict[str, Any] = field(default_factory=dict)
    # Offset in `text` at which each page starts (page n at index n - 1); None
    # when the format has no pages or the extractor does not report them.
    page_starts: list[int] | None = None


def _ascii_filename(name: str) -> str:
    normalized = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(c for c in normalized if c.isprintable() and c not in '"\\')
    return cleaned or "file"


def _first_str(metadata: dict[str, Any], key: str) -> str | None:
    value = metadata.get(key)
    if isinstance(value, list):
        value = value[0] if value else None
    return value if isinstance(value, str) else None


def _first_of(metadata: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = _first_str(metadata, key)
        if value:
            return value
    return None


def _retry_after(response: httpx.Response) -> float | None:
    """Delay-seconds from Retry-After, capped; None when absent, an HTTP date or
    not a usable number."""
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    # float() accepts "nan", and time.sleep(nan) raises ValueError, which would
    # escape the per-document error handling and fail the whole run.
    if math.isnan(seconds) or seconds < 0:
        return None
    return min(seconds, _MAX_RETRY_AFTER)


class _XhtmlError(Exception):
    """Tika's XHTML could not be read."""


def _from_xhtml(content: str) -> tuple[str, list[int]]:
    try:
        return xhtml_text(content)
    except Exception as exc:  # noqa: BLE001 - any parser failure means "no pages"
        raise _XhtmlError(f"{type(exc).__name__}: {exc}") from exc


def _embedded_text(content: str, *, xhtml: bool) -> str:
    return _from_xhtml(content)[0] if xhtml else content


class TikaClient:
    """Synchronous Tika client with bounded retries."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 300.0,
        connect_timeout: float = 5.0,
        ocr_language: str = "deu+eng",
        pdf_ocr_strategy: str = "auto",
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout, connect=connect_timeout),
            transport=transport,
        )
        self._ocr_language = ocr_language
        self._pdf_ocr_strategy = pdf_ocr_strategy
        self._sleep = sleep

    def close(self) -> None:
        self._client.close()

    def ping(self) -> bool:
        """Reachability probe for /health dependency reporting."""
        try:
            response = self._client.get("/tika")
            return response.status_code < 500
        except httpx.HTTPError:
            return False

    def extract(
        self, path: Path, filename: str | None = None, *, pages: bool = False
    ) -> ExtractionResult:
        """Extract one file. ``pages`` asks for page boundaries (PDF only)."""
        if pages:
            response = self._put("/rmeta/xml", path, filename)
            try:
                return self._parse(response, xhtml=True)
            except _XhtmlError as exc:
                # Not worth failing the document over: the text alone is what
                # every release before page numbers indexed.
                log.warning("reading pages failed (%s); extracting without them", exc)
        return self._parse(self._put("/rmeta/text", path, filename))

    def _put(self, endpoint: str, path: Path, filename: str | None) -> httpx.Response:
        name = _ascii_filename(filename or path.name)
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/octet-stream",
            "Content-Disposition": f'attachment; filename="{name}"',
            # Honoured by Tika 3.x only. 4.x ignores per-request configuration
            # headers; there OCR is set in the server's own configuration.
            "X-Tika-PDFOcrStrategy": self._pdf_ocr_strategy,
            "X-Tika-OCRLanguage": self._ocr_language,
            "X-Tika-PDFextractInlineImages": "false",
        }

        last_error: Exception | None = None
        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                with path.open("rb") as body:
                    response = self._client.put(endpoint, content=body, headers=headers)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < len(_RETRY_DELAYS):
                    self._sleep(_RETRY_DELAYS[attempt])
                    continue
                raise TikaError(f"tika unreachable: {exc}", terminal=False) from exc

            if response.status_code == 429:
                # Tika 4.x: every forked parser is busy. Nothing failed, the same
                # request can succeed later, so this must never be terminal.
                last_error = httpx.HTTPStatusError(
                    "tika returned 429", request=response.request, response=response
                )
                if attempt < len(_RETRY_DELAYS):
                    self._sleep(_retry_after(response) or _RETRY_DELAYS[attempt])
                    continue
                raise TikaError(
                    "tika stayed busy (429) after retries", terminal=False
                ) from last_error
            if response.status_code == 422:
                raise TikaError(
                    "tika cannot parse this file (unsupported or encrypted)", terminal=True
                )
            if 400 <= response.status_code < 500:
                raise TikaError(
                    f"tika rejected the request with {response.status_code}", terminal=True
                )
            if response.status_code >= 500:
                last_error = httpx.HTTPStatusError(
                    f"tika returned {response.status_code}",
                    request=response.request,
                    response=response,
                )
                if attempt < len(_RETRY_DELAYS):
                    # 4.x answers 503 with Retry-After while a crashed parser is replaced.
                    self._sleep(_retry_after(response) or _RETRY_DELAYS[attempt])
                    continue
                raise TikaError(
                    f"tika kept failing with {response.status_code}", terminal=False
                ) from last_error

            return response

        raise TikaError(f"tika unreachable: {last_error}", terminal=False)  # pragma: no cover

    def _parse(self, response: httpx.Response, *, xhtml: bool = False) -> ExtractionResult:
        try:
            elements = response.json()
        except ValueError as exc:
            raise TikaError("tika returned invalid JSON", terminal=False) from exc
        if not isinstance(elements, list) or not elements:
            raise TikaError("tika returned an empty envelope", terminal=False)

        container = elements[0]
        if not isinstance(container, dict):
            raise TikaError("tika returned a malformed envelope", terminal=False)

        text = _first_of(container, _CONTENT_KEYS) or ""
        page_starts: list[int] | None = None
        if xhtml:
            text, page_starts = _from_xhtml(text)
            text, page_starts = strip_with_pages(text, page_starts)
        media_type = _first_str(container, "Content-Type")
        title = _first_str(container, "dc:title")
        pages_raw = _first_str(container, "xmpTPg:NPages")
        try:
            pages = int(pages_raw) if pages_raw else None
        except ValueError:
            pages = None

        exceptions = [
            f"{key}: {value}"
            for key, value in container.items()
            if key.startswith(_EXCEPTION_PREFIXES)
        ]

        embedded: list[EmbeddedDocument] = []
        for element in elements[1:]:
            if not isinstance(element, dict):
                continue
            embedded_name = _first_of(element, _EMBEDDED_NAME_KEYS) or (
                f"embedded-{len(embedded) + 1}"
            )
            embedded.append(
                EmbeddedDocument(
                    name=embedded_name.lstrip("/"),
                    text=_embedded_text(_first_of(element, _CONTENT_KEYS) or "", xhtml=xhtml),
                    media_type=_first_str(element, "Content-Type"),
                )
            )

        return ExtractionResult(
            text=text.strip(),
            media_type=media_type,
            title=title.strip() if title else None,
            pages=pages,
            exceptions=exceptions,
            embedded=embedded,
            metadata={k: v for k, v in container.items() if k not in _CONTENT_KEYS},
            page_starts=page_starts or None,
        )
