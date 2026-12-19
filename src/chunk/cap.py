"""Hard character cap applied after every chunker.

The chunkers count words. A word count does not bound the tokens the
embedding model sees: a spreadsheet row or a table line without spaces is one
"word" of thousands of characters. Capping by characters needs no tokenizer,
so the ingester never has to download one.
"""

_BREAKS = ("\n\n", "\n", " ")


def _split_once(text: str, max_chars: int) -> tuple[str, str]:
    """Cut ``text`` at the last natural break inside ``max_chars``; at
    ``max_chars`` itself when the window holds no break in its second half."""
    window = text[:max_chars]
    for separator in _BREAKS:
        cut = window.rfind(separator)
        if cut >= max_chars // 2:
            return text[:cut].rstrip(), text[cut + len(separator) :].lstrip()
    return text[:max_chars], text[max_chars:]


def split_text(text: str, max_chars: int) -> list[str]:
    """Pieces of at most ``max_chars`` characters, cut at paragraph, line or
    word breaks where possible."""
    pieces: list[str] = []
    rest = text.strip()
    while len(rest) > max_chars:
        head, rest = _split_once(rest, max_chars)
        if head:
            pieces.append(head)
    if rest:
        pieces.append(rest)
    return pieces


def cap_chunks(chunks: list[str], max_chars: int | None) -> list[str]:
    """Split every chunk longer than ``max_chars``; None leaves them untouched."""
    if max_chars is None:
        return chunks
    capped: list[str] = []
    for chunk in chunks:
        if len(chunk) <= max_chars:
            capped.append(chunk)
        else:
            capped.extend(split_text(chunk, max_chars))
    return capped


def halve(text: str) -> list[str]:
    """Two pieces of about half the length, cut at a break near the middle.
    Used when the embeddings endpoint rejects a chunk as too long."""
    stripped = text.strip()
    if len(stripped) < 2:
        return [stripped] if stripped else []
    target = max(1, (len(stripped) + 1) // 2)
    head, tail = _split_once(stripped, target)
    if not tail:
        head, tail = stripped[:target], stripped[target:]
    return [piece for piece in (head, tail) if piece]
