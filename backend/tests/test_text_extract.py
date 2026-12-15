from io import BytesIO

import pytest
from app.services.text_extract import extract_text
from docx import Document as DocxDocument

DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def test_extract_text_includes_docx_table_cells() -> None:
    document = DocxDocument()
    document.add_paragraph("Первый абзац")
    table = document.add_table(rows=4, cols=2)
    table.cell(0, 0).text = "Сторона"
    table.cell(0, 1).text = "Сумма"
    table.cell(1, 0).text = "Арендатор"
    table.cell(1, 1).text = "100 000"
    table.cell(3, 0).merge(table.cell(3, 1)).text = "Примечание"
    document.add_paragraph("Итого: 100 000")
    buffer = BytesIO()
    document.save(buffer)

    text = extract_text(raw=buffer.getvalue(), content_type=DOCX_CONTENT_TYPE, filename="doc.docx")

    assert "Первый абзац" in text
    assert "Сторона | Сумма" in text
    assert "Арендатор | 100 000" in text
    # the third row is empty and must not produce a separator-only line
    assert "\n | " not in text
    # paragraphs and tables keep document order
    assert text.index("Первый абзац") < text.index("Сторона") < text.index("Итого")
    # a merged cell repeats its text in row.cells but must appear once per row
    assert text.count("Примечание") == 1


def _minimal_pdf(text: str) -> bytes:
    stream = f"BT /F1 24 Tf 100 700 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF"
    ).encode()
    return bytes(out)


def test_extract_text_from_txt() -> None:
    text = extract_text(
        raw="Первая строка\nВторая строка".encode(), content_type="text/plain", filename="note.txt"
    )
    assert "Первая строка" in text
    assert "Вторая строка" in text


def test_extract_text_from_pdf() -> None:
    text = extract_text(
        raw=_minimal_pdf("Hello PDF"), content_type="application/pdf", filename="doc.pdf"
    )
    assert "Hello PDF" in text


def test_extract_text_broken_pdf_raises() -> None:
    with pytest.raises(Exception):  # noqa: B017 - any parse failure is an extraction error
        extract_text(raw=b"this is not a pdf", content_type="application/pdf", filename="doc.pdf")


def test_extract_text_broken_docx_raises() -> None:
    with pytest.raises(Exception):  # noqa: B017 - corrupt pdf: parser-specific error
        extract_text(raw=b"this is not a docx", content_type=DOCX_CONTENT_TYPE, filename="doc.docx")


def test_extract_text_unsupported_type_raises_value_error() -> None:
    with pytest.raises(ValueError, match="Unsupported file"):
        extract_text(raw=b"{}", content_type="application/json", filename="data.bin")
