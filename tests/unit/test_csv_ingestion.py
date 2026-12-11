"""FAQ CSV parsing without database writes."""

from pathlib import Path

import pytest

from app.services.markdown_ingestion import IngestionError, extract_csv

FAQ = Path("data/course_pack/fixtures/legacy_formats/faq.csv")
PAYMENT = {
    "heading": "оплата",
    "level": 1,
    "text": "Вопрос: Принимаете карты?\nОтвет: Да, оплата после работ",
}


def test_real_csv_keeps_records_and_quoted_comma():
    text, sections = extract_csv(FAQ.read_bytes())
    assert len(sections) == 4
    assert [s["heading"] for s in sections] == ["процессы", "режим", "оплата", "процессы"]
    assert sections[2] == PAYMENT
    assert "Как отменить заявку?" in sections[0]["text"]
    assert "Работаете с юрлицами?" in sections[3]["text"]
    assert text == "\n\n".join(f"{s['heading']}\n{s['text']}" for s in sections)


def test_header_mapping_bom_escaped_quotes_and_multiline():
    text, sections = extract_csv(
        '\ufeffsection,answer,question\r\nоплата,"Да, ""картой""\nпосле работ",Карты?\r\n'.encode()
    )
    assert sections == [
        {
            "heading": "оплата",
            "level": 1,
            "text": 'Вопрос: Карты?\nОтвет: Да, "картой"\nпосле работ',
        }
    ]
    assert text == 'оплата\nВопрос: Карты?\nОтвет: Да, "картой"\nпосле работ'


@pytest.mark.parametrize(
    "raw,reason",
    [
        (b"", "csv_invalid_header"),
        (b"question,answer,answer\n", "csv_invalid_header"),
        (b"question,answer,section,extra\n", "csv_invalid_header"),
        (b"question,answer\n", "csv_invalid_header"),
        (b"question,answer,section\n", "csv_empty_data"),
        (b"\xff", "invalid_utf8"),
        (b"question,answer,section\nq,a\n", "csv_field_count: row=1"),
        (b"question,answer,section\nq,a,s,extra\n", "csv_field_count: row=1"),
        (b"question,answer,section\nq, ,s\n", "csv_empty_field: row=1; field=answer"),
        (b"question,answer,section\nq,a,\n", "csv_empty_field: row=1; field=section"),
        (b"question,answer,section\n,a,s\n", "csv_empty_field: row=1; field=question"),
        (b"question,answer,section\nq,\x00,s\n", "csv_nul: row=1"),
        (b'question,answer,section\nq,"unterminated,s\n', "csv_parse_error: row=1"),
        (b'question,answer,section\nq,"answer"junk,s\n', "csv_parse_error: row=1"),
        (b'question,answer,section\nq,an"swer,s\n', "csv_invalid_quotes: row=1"),
        (
            b'question,answer,section\nq,"multiline\nanswer",s\nq,bad"quote,s\n',
            "csv_invalid_quotes: row=2",
        ),
    ],
)
def test_csv_errors(raw, reason):
    with pytest.raises(IngestionError, match=reason):
        extract_csv(raw)
