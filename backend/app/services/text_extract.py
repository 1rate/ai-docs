from dataclasses import dataclass
from io import BytesIO
from typing import Optional

from docx import Document as DocxDocument
from docx.text.paragraph import Paragraph
from pypdf import PdfReader


@dataclass(frozen=True)
class ExtractedPage:
    text: str
    page_number: Optional[int] = None


def _decode_text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1251", errors="replace")


def extract_pages(*, raw: bytes, content_type: str, filename: str) -> list[ExtractedPage]:
    lowered = filename.lower()
    if content_type == "application/pdf" or lowered.endswith(".pdf"):
        return _pages_from_pdf(raw)
    if (
        content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        or lowered.endswith(".docx")
    ):
        return [ExtractedPage(text=_from_docx(raw))]
    if content_type.startswith("text/") or lowered.endswith(".txt"):
        return [ExtractedPage(text=_decode_text(raw))]
    raise ValueError(f"Unsupported file for indexing: {content_type}")


def _pages_from_pdf(raw: bytes) -> list[ExtractedPage]:
    reader = PdfReader(BytesIO(raw))
    # Keep blank pages too: their position matters for page_count and for the
    # page numbers of the pages after them.
    return [
        ExtractedPage(text=page.extract_text() or "", page_number=index)
        for index, page in enumerate(reader.pages, start=1)
    ]


def _from_docx(raw: bytes) -> str:
    document = DocxDocument(BytesIO(raw))
    parts: list[str] = []
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            text = block.text.strip()
            if text:
                parts.append(text)
            continue
        for row in block.rows:
            cells: list[str] = []
            for cell in row.cells:
                text = cell.text.strip()
                # merged cells repeat the same cell object in row.cells
                if text and (not cells or cells[-1] != text):
                    cells.append(text)
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts).strip()
