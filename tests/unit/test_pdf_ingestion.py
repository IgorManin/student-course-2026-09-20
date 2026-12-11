"""Text PDF pages, exact fixture wording and explicit no-text errors."""

from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.services import markdown_ingestion as ingestion

SOURCE = Path("data/course_pack/fixtures/legacy_formats/garantia_usloviya.pdf")
SCAN = Path("data/course_pack/fixtures/legacy_formats/reglament_vyezda_SCAN.pdf")
SENTENCES = [
    "Гарантия на выполненные работы — 12 месяцев с даты акта.",
    "Гарантия не распространяется на повреждения по вине клиента.",
    "Для гарантийного случая необходим номер заявки и акт.",
    "Срок рассмотрения обращения по гарантии — 3 рабочих дня.",
]
PAGE_TEXT = "Условия гарантии\n" + "\n".join(SENTENCES)
EXPECTED = [{"heading": "Страница 1", "level": 1, "page": 1, "text": PAGE_TEXT}]
BROKEN = b"%PDF-1.7\nbroken\n%%EOF"


def small_pdf(*texts):
    """Minimal real PDF pages with ASCII text, or None for a blank page."""
    writer = PdfWriter()
    for text in texts:
        page = writer.add_blank_page(width=300, height=300)
        if text is not None:
            font = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
            )
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 20 250 Td ({text}) Tj ET".encode("ascii"))
            page[NameObject("/Contents")] = stream
    output = BytesIO()
    writer.write(output)
    writer.close()
    return output.getvalue()


def test_real_pdf_preserves_title_all_sentences_and_page():
    text, sections = ingestion.extract_pdf(SOURCE.read_bytes())
    assert sections == EXPECTED
    assert text == "Страница 1\n" + PAGE_TEXT


def test_two_text_pages_keep_order_and_physical_numbers():
    text, sections = ingestion.extract_pdf(small_pdf("First page", "Second page"))
    assert sections == [
        {"heading": "Страница 1", "level": 1, "page": 1, "text": "First page"},
        {"heading": "Страница 2", "level": 1, "page": 2, "text": "Second page"},
    ]
    assert text == "Страница 1\nFirst page\n\nСтраница 2\nSecond page"


@pytest.mark.parametrize(
    "raw,reason",
    [
        (SCAN.read_bytes(), "pdf_no_text: page=1"),
        (small_pdf("First page", None), "pdf_no_text: page=2"),
        (small_pdf("   "), "pdf_no_text: page=1"),
        (BROKEN, "pdf_parse_error"),
        (small_pdf(), "pdf_parse_error"),
    ],
)
def test_pdf_errors(raw, reason):
    with pytest.raises(ingestion.IngestionError, match=reason):
        ingestion.extract_pdf(raw)


def test_preserves_internal_paragraphs_and_only_removes_final_newlines(monkeypatch):
    reader = Mock(pages=[Mock(extract_text=Mock(return_value=" Title\n\nBody \n\r\n"))])
    loader = Mock(return_value=reader)
    monkeypatch.setattr(ingestion, "PdfReader", loader)
    _, sections = ingestion.extract_pdf(b"verified bytes")
    assert sections[0]["text"] == " Title\n\nBody "
    assert loader.call_args.args[0].getvalue() == b"verified bytes"
    assert loader.call_args.kwargs == {"strict": True}


def test_error_reading_second_page_does_not_return_partial_result(monkeypatch):
    reader = Mock(
        pages=[
            Mock(extract_text=Mock(return_value="First page")),
            Mock(extract_text=Mock(side_effect=ValueError("broken content stream"))),
        ]
    )
    monkeypatch.setattr(ingestion, "PdfReader", Mock(return_value=reader))
    with pytest.raises(ingestion.IngestionError, match="pdf_parse_error"):
        ingestion.extract_pdf(b"input")
