"""Character cap after chunking, and the halving used on a rejected chunk."""

from chunk.cap import cap_chunks, halve, split_text


def test_none_leaves_chunks_untouched() -> None:
    chunks = ["a" * 10_000, "short"]
    assert cap_chunks(chunks, None) is chunks


def test_short_chunks_pass_unchanged() -> None:
    assert cap_chunks(["one", "two"], 200) == ["one", "two"]


def test_long_chunk_without_spaces_is_cut_hard() -> None:
    # A table row without a single space: one "word" for the word chunkers.
    row = "x" * 1050
    pieces = cap_chunks([row], 200)
    assert all(len(piece) <= 200 for piece in pieces)
    assert "".join(pieces) == row


def test_cut_prefers_paragraph_then_line_then_word_breaks() -> None:
    text = ("word " * 30).strip() + "\n\n" + ("next " * 30).strip()
    pieces = split_text(text, 200)
    assert pieces[0] == ("word " * 30).strip()
    assert all(len(piece) <= 200 for piece in pieces)


def test_order_is_kept_across_chunks() -> None:
    pieces = cap_chunks(["first", "y" * 450, "last"], 200)
    assert pieces[0] == "first"
    assert pieces[-1] == "last"
    assert "".join(pieces[1:-1]) == "y" * 450


def test_halve_splits_near_the_middle() -> None:
    text = "alpha beta gamma delta epsilon zeta eta theta"
    head, tail = halve(text)
    assert head and tail
    assert f"{head} {tail}" == text


def test_halve_without_breaks() -> None:
    assert halve("abcdef") == ["abc", "def"]


def test_halve_of_tiny_text() -> None:
    assert halve("a") == ["a"]
    assert halve("  ") == []
