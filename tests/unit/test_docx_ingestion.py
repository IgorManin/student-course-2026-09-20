"""DOCX body order, exact wording and positional table cells."""

from io import BytesIO
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from docx import Document

from app.services import markdown_ingestion as ingestion

SOURCE = Path("data/course_pack/fixtures/legacy_formats/zony_i_pravila.docx")
TITLE = "Зоны обслуживания и правила выезда"
AREAS = (
    "Обслуживаемые районы: Центральный, Адмиралтейский, Василеостровский, Петроградский, "
    "Московский, Фрунзенский, Невский, Калининский, Выборгский, Приморский, Кировский, "
    "Красногвардейский."
)
SUBURBS = (
    "Пригороды не обслуживаются: Пушкин, Колпино, Кронштадт, Петергоф, Сестрорецк, Всеволожск."
)
TIMING = "Время выезда мастера: в течение 24 часов, для срочных — в день обращения."
PLANNED = "Тип: Плановое ТО\nСрок: по записи"
EXPECTED = [
    {"heading": TITLE, "level": 1, "text": ""},
    {"heading": "Абзац 2", "level": 2, "text": AREAS},
    {"heading": "Абзац 3", "level": 2, "text": SUBURBS},
    {"heading": "Абзац 4", "level": 2, "text": TIMING},
    {"heading": "Таблица 1 — строка 2", "level": 2, "text": "Тип: Обычная\nСрок: 24 часа"},
    {"heading": "Таблица 1 — строка 3", "level": 2, "text": "Тип: Срочная\nСрок: в день обращения"},
    {"heading": "Таблица 1 — строка 4", "level": 2, "text": PLANNED},
]


def as_bytes(document):
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


def corrupt_docx():
    """A real ZIP package whose main document XML cannot be parsed."""
    output = BytesIO()
    with ZipFile(SOURCE) as original, ZipFile(output, "w", ZIP_DEFLATED) as broken:
        for name in original.namelist():
            broken.writestr(
                name, b"<broken" if name == "word/document.xml" else original.read(name)
            )
    return output.getvalue()


def test_real_docx_exact_sections_and_text():
    text, sections = ingestion.extract_docx(SOURCE.read_bytes())
    assert sections == EXPECTED
    assert text == "\n\n".join(
        "\n".join(v for v in (s["heading"], s["text"]) if v) for s in EXPECTED
    )


def test_interleaved_blocks_and_empty_middle_cell():
    doc = Document()
    doc.add_paragraph("До таблицы")
    table = doc.add_table(rows=2, cols=3)
    for cell, value in zip(table.rows[0].cells, ["Тип", "Примечание", "Срок"], strict=True):
        cell.text = value
    table.cell(1, 0).text = "Плановое ТО"
    table.cell(1, 2).text = "по записи"
    doc.add_paragraph("После таблицы")
    assert ingestion.extract_docx(as_bytes(doc))[1] == [
        {"heading": "Абзац 1", "level": 2, "text": "До таблицы"},
        {
            "heading": "Таблица 1 — строка 2",
            "level": 2,
            "text": "Тип: Плановое ТО\nПримечание: \nСрок: по записи",
        },
        {"heading": "Абзац 2", "level": 2, "text": "После таблицы"},
    ]


@pytest.mark.parametrize("raw", [b"not a docx", corrupt_docx()])
def test_broken_document(raw):
    with pytest.raises(ingestion.IngestionError, match=r"^docx_parse_error$"):
        ingestion.extract_docx(raw)


def test_failure_during_body_iteration_returns_no_partial_result(monkeypatch):
    doc = Document()
    first = doc.add_paragraph("Already read")

    def broken_blocks():
        yield first
        raise ValueError("corrupt body")

    monkeypatch.setattr(
        ingestion, "Document", Mock(return_value=Mock(iter_inner_content=broken_blocks))
    )
    with pytest.raises(ingestion.IngestionError, match=r"^docx_parse_error$"):
        ingestion.extract_docx(b"input")


@pytest.mark.parametrize("kind", ["merged", "nested"])
def test_complex_table_is_rejected_explicitly(kind):
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Тип"
    table.cell(0, 1).text = "Срок"
    if kind == "merged":
        table.cell(1, 0).merge(table.cell(1, 1))
    else:
        table.cell(1, 0).add_table(rows=1, cols=1)
    with pytest.raises(ingestion.IngestionError, match="docx_unsupported_table"):
        ingestion.extract_docx(as_bytes(doc))
