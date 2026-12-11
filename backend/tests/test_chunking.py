from app.services.chunking import split_pages, split_text
from app.services.text_extract import ExtractedPage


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
