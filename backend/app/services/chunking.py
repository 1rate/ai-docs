import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Optional

from app.core.config import settings
from app.services.text_extract import ExtractedPage


@dataclass(frozen=True)
class TextChunk:
    content: str
    page_number: Optional[int] = None
    section_title: Optional[str] = None
    section_number: Optional[str] = None
    # Offsets into the raw extracted text of that page (before whitespace
    # normalization), so a reader can locate this chunk in the source page.
    char_start: Optional[int] = None
    char_end: Optional[int] = None


# shortcut: only explicit legal headings are detected; numbered lists/headings
# in other styles stay sectionless until a DOCX/PDF heading source exists.
_HEADING_RE = re.compile(
    r"^\s*(?:Статья|Глава|Раздел|Параграф|Приложение|Часть)\s+"
    r"([0-9A-Za-zА-Яа-я]+(?:\.[0-9A-Za-zА-Яа-я]+)*)\b",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"\S+")


@dataclass
class _Segment:
    text: str
    page_number: Optional[int]
    page_start: int
    section_title: Optional[str] = None
    section_number: Optional[str] = None


def _segments(pages: Sequence[ExtractedPage]) -> list[_Segment]:
    segments: list[_Segment] = []
    current: Optional[_Segment] = None
    for page in pages:
        offset = 0
        for raw_line in page.text.splitlines(keepends=True):
            line = raw_line.rstrip("\r\n")
            match = _HEADING_RE.match(line)
            if match:
                current = _Segment(
                    text=raw_line,
                    page_number=page.page_number,
                    page_start=offset,
                    section_title=line.strip()[:500],
                    section_number=match.group(1).rstrip("."),
                )
                segments.append(current)
            elif current is None or current.page_number != page.page_number:
                # A chunk never spans pages, so a new page starts a new segment
                # (keeping the current heading of the document).
                current = _Segment(
                    text=raw_line,
                    page_number=page.page_number,
                    page_start=offset,
                    section_title=current.section_title if current else None,
                    section_number=current.section_number if current else None,
                )
                segments.append(current)
            else:
                current.text += raw_line
            offset += len(raw_line)
    return segments


def _clean_with_map(raw: str) -> tuple[str, list[int]]:
    """Collapse whitespace like split(), remembering each cleaned char's raw index."""
    parts: list[str] = []
    raw_map: list[int] = []
    for token in _TOKEN_RE.finditer(raw):
        if parts:
            parts.append(" ")
            raw_map.append(token.start() - 1)
        for index, char in enumerate(token.group()):
            parts.append(char)
            raw_map.append(token.start() + index)
    return "".join(parts), raw_map


def split_pages(
    pages: Sequence[ExtractedPage],
    *,
    chunk_size: Optional[int] = None,
    chunk_overlap: Optional[int] = None,
) -> list[TextChunk]:
    # Chunks never cross page/heading boundaries (unlike main's global
    # split_text): provenance stays exact, but segment tails can be small
    # chunks and overlap is not carried across a boundary.
    size = chunk_size if chunk_size is not None else settings.chunk_size
    overlap = chunk_overlap if chunk_overlap is not None else settings.chunk_overlap
    if size <= 0:
        raise ValueError("chunk_size must be positive")
    if overlap < 0 or overlap >= size:
        raise ValueError("chunk_overlap must be >= 0 and < chunk_size")

    chunks: list[TextChunk] = []
    for segment in _segments(pages):
        cleaned, raw_map = _clean_with_map(segment.text)
        if not cleaned:
            continue
        start = 0
        length = len(cleaned)
        while start < length:
            end = min(start + size, length)
            raw_slice = cleaned[start:end]
            content = raw_slice.strip()
            if content:
                actual_start = start + (len(raw_slice) - len(raw_slice.lstrip()))
                actual_end = actual_start + len(content)
                chunks.append(
                    TextChunk(
                        content=content,
                        page_number=segment.page_number,
                        section_title=segment.section_title,
                        section_number=segment.section_number,
                        char_start=segment.page_start + raw_map[actual_start],
                        char_end=segment.page_start + raw_map[actual_end - 1] + 1,
                    )
                )
            if end >= length:
                break
            start = end - overlap
    return chunks


def split_text(
    text: str,
    *,
    chunk_size: Optional[int] = None,
    chunk_overlap: Optional[int] = None,
) -> list[str]:
    return [
        chunk.content
        for chunk in split_pages(
            [ExtractedPage(text=text)],
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
    ]
