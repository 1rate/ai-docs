from io import BytesIO

from docx import Document as DocxDocument
from docx.text.paragraph import Paragraph
from pypdf import PdfReader


def extract_text(*, raw: bytes, content_type: str, filename: str) -> str:
    lowered = filename.lower()
    if content_type == "application/pdf" or lowered.endswith(".pdf"):
        return _from_pdf(raw)
    if (
        content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        or lowered.endswith(".docx")
    ):
        return _from_docx(raw)
    if content_type.startswith("text/") or lowered.endswith(".txt"):
        return raw.decode("utf-8", errors="ignore")
    raise ValueError(f"Unsupported file for indexing: {content_type}")


def _from_pdf(raw: bytes) -> str:
    reader = PdfReader(BytesIO(raw))
    parts = []
    for page in reader.pages:
        text = page.extract_text() or ""
        if text.strip():
            parts.append(text)
    return "\n".join(parts).strip()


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
