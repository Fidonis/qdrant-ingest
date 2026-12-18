"""Text and page boundaries from Tika's XHTML.

``/rmeta/text`` gives the text of a PDF without any trace of its pages.
``/rmeta/xml`` gives the same parse as XHTML, where the PDF parser wraps every
page in ``<div class="page">``. The text is the concatenation of every text
node of that document, head included, which is exactly what Tika's own text
handler writes (checked against Tika 4.2: byte for byte the same string, title
and entities included). So reading the XHTML costs one request, like before,
and changes no extracted text -- ``text_sha`` and the chunks of an unchanged
document stay what they were.

The parser is the lenient one from the standard library: it never resolves
external entities or a DTD, and a document it cannot make sense of yields its
character data without pages rather than an error.
"""

from html.parser import HTMLParser


class _PageTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.length = 0
        self.page_starts: list[int] = []
        self._depth = 0
        self._page_depth: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if (
            tag == "div"
            and self._page_depth is None
            and any(name == "class" and value == "page" for name, value in attrs)
        ):
            self._page_depth = self._depth
            self.page_starts.append(self.length)
        self._depth += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # <p />, <meta ... />: no content, no nesting.
        return

    def handle_endtag(self, tag: str) -> None:
        self._depth = max(0, self._depth - 1)
        if tag == "div" and self._page_depth == self._depth:
            self._page_depth = None

    def handle_data(self, data: str) -> None:
        self.parts.append(data)
        self.length += len(data)


def xhtml_text(xhtml: str) -> tuple[str, list[int]]:
    """The text of a Tika XHTML document and the offset at which each page starts.

    The text is not stripped. The offsets index into it; an empty list means
    the document has no page markers (every format but PDF).
    """
    parser = _PageTextParser()
    parser.feed(xhtml)
    parser.close()
    return "".join(parser.parts), parser.page_starts


def strip_with_pages(text: str, page_starts: list[int]) -> tuple[str, list[int]]:
    """``text.strip()`` with the page offsets moved along.

    A page that starts inside the stripped lead begins at 0; one that starts in
    the stripped tail begins at the end. Consecutive pages with the same start
    stay separate entries, so page n is always ``page_starts[n - 1]``.
    """
    lead = len(text) - len(text.lstrip())
    stripped = text.strip()
    return stripped, [min(len(stripped), max(0, start - lead)) for start in page_starts]

