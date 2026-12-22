import pytest
from app.services.chunking import split_pages
from app.services.text_extract import ExtractedPage


def split_text(
    text: str,
    *,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
) -> list[str]:
    return [
        chunk.content
        for chunk in split_pages(
            [ExtractedPage(text=text)],
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
    ]


def test_split_text_empty() -> None:
    assert split_text("") == []
    assert split_text("   ") == []


def test_split_text_respects_size_and_overlap() -> None:
    text = "word " * 50
    chunks = split_text(text, chunk_size=40, chunk_overlap=10)
    assert len(chunks) >= 2
    assert all(len(chunk) <= 40 for chunk in chunks)


def test_split_pages_offsets_point_into_raw_page_text() -> None:
    page_three_text = (
        "вводный текст без раздела\nСтатья 12. Оплата\nпервая страница текст первой страницы"
    )
    pages = [
        ExtractedPage(text=page_three_text, page_number=3),
        ExtractedPage(text="вторая страница", page_number=4),
    ]
    chunks = split_pages(pages, chunk_size=30, chunk_overlap=5)
    assert chunks
    assert {chunk.page_number for chunk in chunks} == {3, 4}
    for chunk in chunks:
        source = next(p.text for p in pages if p.page_number == chunk.page_number)
        assert chunk.char_start is not None and chunk.char_end is not None
        raw_slice = source[chunk.char_start : chunk.char_end]
        # Content is the whitespace-normalized slice of the raw page text.
        assert " ".join(raw_slice.split()) == chunk.content
    heading_at = page_three_text.index("Статья")
    section_chunks = [c for c in chunks if c.page_number == 3 and c.section_number == "12"]
    assert section_chunks
    assert all(c.char_start is not None and c.char_start >= heading_at for c in section_chunks)
    assert "Оплата" in (section_chunks[0].section_title or "")
    pre_heading = [c for c in chunks if c.page_number == 3 and c.section_number is None]
    assert pre_heading
    assert all(c.char_end is not None and c.char_end <= heading_at for c in pre_heading)


def test_split_text_covers_every_token_without_holes_or_reordering() -> None:
    # I3 (split_text properties): merging chunks back (deduping the overlap)
    # must reproduce the original token stream exactly — no holes, no dupes.
    tokens = [f"w{i:03d}" for i in range(120)]
    text = " ".join(tokens)
    chunks = split_text(text, chunk_size=50, chunk_overlap=10)
    assert len(chunks) >= 3
    assert all(len(c) <= 50 for c in chunks)

    merged: list[str] = []
    for chunk in chunks:
        chunk_tokens = chunk.split()
        # largest overlap between merged tail and this chunk's head
        overlap = 0
        for k in range(min(len(merged), len(chunk_tokens)), 0, -1):
            if merged[-k:] == chunk_tokens[:k]:
                overlap = k
                break
        merged.extend(chunk_tokens[overlap:])
    assert merged == tokens


def test_split_text_overlap_is_real_and_smaller_than_size() -> None:
    text = " ".join(f"t{i:02d}" for i in range(60))
    chunks = split_pages([ExtractedPage(text=text)], chunk_size=41, chunk_overlap=15)
    assert len(chunks) >= 2
    # Exact overlap: chunk2 starts exactly 15 chars before chunk1 ends, and
    # its content is that char slice of the source (no boundary at a space,
    # so stripping cannot shift the offsets).
    assert chunks[0].char_end - chunks[1].char_start == 15
    assert chunks[1].content == text[chunks[1].char_start : chunks[1].char_end]


def test_split_pages_misaligned_boundaries_cover_every_char() -> None:
    # Review finding: boundaries NOT multiples of the token stride cut
    # mid-token; char offsets must still tile the page with no gaps.
    tokens = [f"w{i:03d}" for i in range(120)]
    text = " ".join(tokens)
    chunks = split_pages([ExtractedPage(text=text)], chunk_size=47, chunk_overlap=10)
    assert len(chunks) >= 3
    assert chunks[0].char_start == 0
    assert chunks[-1].char_end == len(text)
    for prev, cur in zip(chunks, chunks[1:]):
        assert cur.char_start <= prev.char_end, "gap between chunks"
        assert cur.char_start < prev.char_end, "expected real overlap"
    for chunk in chunks:
        assert chunk.content == text[chunk.char_start : chunk.char_end]


def test_split_pages_empty_page_and_heading_carries_to_next_page() -> None:
    pages = [
        ExtractedPage(text="Статья 5. Ответственность\nпервый текст", page_number=1),
        ExtractedPage(text="   \n  ", page_number=2),
        ExtractedPage(text="продолжение на следующей странице", page_number=3),
    ]
    chunks = split_pages(pages, chunk_size=200, chunk_overlap=0)
    assert {c.page_number for c in chunks} == {1, 3}
    page3 = [c for c in chunks if c.page_number == 3]
    assert page3 and all(c.section_number == "5" for c in page3)
    assert all("Ответственность" in (c.section_title or "") for c in page3)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"chunk_size": 0},
        {"chunk_size": -5},
        {"chunk_size": 10, "chunk_overlap": 10},
        {"chunk_size": 10, "chunk_overlap": 11},
        {"chunk_size": 10, "chunk_overlap": -1},
    ],
)
def test_split_text_rejects_invalid_parameters(kwargs) -> None:
    with pytest.raises(ValueError):
        split_text("some text here", **kwargs)
