"""XLSX extraction preserves positional cells and physical row provenance."""

from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from openpyxl import Workbook, load_workbook

from app.services import markdown_ingestion as ingestion

SLA = Path("data/course_pack/fixtures/legacy_formats/reglament_SLA.xlsx")
HEADERS = ["Тип заявки", "Реакция", "Выезд", "Эскалация при"]
ROWS = [
    ["Обычная", "1 час", "24 часа", "сумма>15000"],
    ["Срочная", "15 мин", "в день", "авария"],
    ["Гарантийная", "2 часа", "3 дня", "повтор дефекта"],
    ["Плановая", "1 день", "по записи", "-"],
]
EXPECTED = [
    {
        "heading": f"SLA — строка {index}",
        "level": 1,
        "text": "\n".join(f"{header}: {value}" for header, value in zip(HEADERS, row, strict=True)),
    }
    for index, row in enumerate(ROWS, 2)
]


def workbook_bytes(rows, headers=HEADERS, title="SLA"):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def test_real_book_keeps_all_headers_values_and_row_order():
    text, sections = ingestion.extract_xlsx(SLA.read_bytes())
    assert sections == EXPECTED
    assert text == "\n\n".join(f"{s['heading']}\n{s['text']}" for s in EXPECTED)


def test_empty_middle_cell_does_not_shift_values():
    raw = workbook_bytes([["Обычная", None, "24 часа", "сумма>15000"]])
    _, sections = ingestion.extract_xlsx(raw)
    assert sections == [
        {
            **EXPECTED[0],
            "text": "Тип заявки: Обычная\nРеакция: \nВыезд: 24 часа\nЭскалация при: сумма>15000",
        }
    ]


def test_sheet_headers_and_physical_rows_come_from_book():
    raw = workbook_bytes([[None, None], [0, "-"]], headers=["Код", "Условие"], title="Другой")
    assert ingestion.extract_xlsx(raw)[1] == [
        {"heading": "Другой — строка 3", "level": 1, "text": "Код: 0\nУсловие: -"}
    ]


@pytest.mark.parametrize(
    "raw,reason",
    [
        (b"not an xlsx", "xlsx_parse_error"),
        (workbook_bytes([]), "xlsx_empty_data"),
        (workbook_bytes([[1, 2]], headers=["A", None]), "xlsx_missing_header"),
        (workbook_bytes([[1, 2, 3]], headers=["A", None, "C"]), "xlsx_invalid_header"),
        (workbook_bytes([[1, 2]], headers=["A", "A"]), "xlsx_duplicate_header"),
        (
            workbook_bytes([ROWS[0], ["Срочная", "=1+1", "в день", "авария"]]),
            "xlsx_formula: sheet=SLA; cell=B3",
        ),
    ],
)
def test_xlsx_errors(raw, reason):
    with pytest.raises(ingestion.IngestionError, match=reason):
        ingestion.extract_xlsx(raw)


@pytest.mark.parametrize("failure", [None, "formula", "read"])
def test_workbook_closes_on_success_and_failure(monkeypatch, failure):
    rows = [ROWS[0], ["Срочная", "=1+1", "в день", "авария"]] if failure == "formula" else ROWS
    workbook = load_workbook(BytesIO(workbook_bytes(rows)), read_only=True)
    close = Mock(wraps=workbook.close)
    monkeypatch.setattr(workbook, "close", close)
    loader = Mock(return_value=workbook)
    monkeypatch.setattr(ingestion, "load_workbook", loader)
    if failure == "read":
        sheet = workbook.worksheets[0]
        original_rows = sheet.iter_rows

        def broken_rows():
            iterator = original_rows()
            yield next(iterator)
            yield next(iterator)
            raise ValueError("broken worksheet stream")

        monkeypatch.setattr(sheet, "iter_rows", broken_rows)
    if failure:
        with pytest.raises(
            ingestion.IngestionError,
            match="xlsx_formula" if failure == "formula" else "xlsx_parse_error",
        ):
            ingestion.extract_xlsx(b"input")
    else:
        assert ingestion.extract_xlsx(b"input")[1] == EXPECTED
    close.assert_called_once()
    assert loader.call_args.kwargs == {"read_only": True, "data_only": False, "keep_links": False}
