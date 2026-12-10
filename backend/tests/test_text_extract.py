from io import BytesIO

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
