"""Strict KB JSON documents; types, order and nested associations are preserved."""

import json
from pathlib import Path

import pytest

from app.services.markdown_ingestion import IngestionError, extract_json, read_manifest

SOURCE = Path("data/course_pack/fixtures/legacy_formats/api_priema.json")
EXPECTED = [
    {"heading": "endpoint", "level": 1, "text": '"/requests"'},
    {"heading": "method", "level": 1, "text": '"POST"'},
    {"heading": "required", "level": 1, "text": '["service", "address", "phone"]'},
    {"heading": "optional", "level": 1, "text": '["preferred_time", "comment"]'},
    {"heading": "auth", "level": 1, "text": '"api-key"'},
    {"heading": "errors", "level": 1, "text": '{"422": "missing required", "401": "no key"}'},
    {"heading": "note", "level": 1, "text": '"описание API приёма — часть базы знаний"'},
]


def test_real_json():
    text, sections = extract_json(SOURCE.read_bytes())
    assert sections == EXPECTED
    assert text == "\n\n".join(s["heading"] + "\n" + s["text"] for s in EXPECTED)


def test_arbitrary_keys_types_and_nested_order():
    data = {"другое": [None, False, 2, 1.5, "текст", {"z": 1, "a": 2}], "": True}
    text, sections = extract_json(json.dumps(data, ensure_ascii=False).encode())
    assert [s["heading"] for s in sections] == list(data)
    assert [json.loads(s["text"]) for s in sections] == list(data.values())
    assert sections[0]["text"].endswith('{"z": 1, "a": 2}]')
    assert text.endswith("\n\ntrue")


@pytest.mark.parametrize("raw", [b'{"endpoint":', b'{"x":"\xff"}', b""])
def test_decode_and_syntax_errors(raw):
    with pytest.raises(IngestionError, match=r"^json_parse_error$"):
        extract_json(raw)


@pytest.mark.parametrize("raw", [b"{}", b"[]", b"[1]", b"null", b"42", b'"text"'])
def test_nonempty_object_required(raw):
    with pytest.raises(IngestionError, match=r"^json_nonempty_object_required$"):
        extract_json(raw)


@pytest.mark.parametrize("raw", [b'{"x":1,"x":2}', b'{"x":[{"a":1,"a":2}]}'])
def test_duplicate_keys_at_any_depth(raw):
    with pytest.raises(IngestionError, match=r"^json_duplicate_key$"):
        extract_json(raw)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_numbers(value):
    with pytest.raises(IngestionError, match=r"^json_parse_error$"):
        extract_json(('{"nested":[' + value + "]}").encode())


def test_manifest_keeps_existing_duplicate_key_contract(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text('[{"file":"first.md","file":"last.md"}]')
    assert read_manifest(manifest) == [{"file": "last.md"}]


def test_invalid_text_key():
    with pytest.raises(IngestionError, match=r"^json_invalid_text$"):
        extract_json(b'{"\\u0000": 1}')


def test_unpaired_surrogate():
    with pytest.raises(IngestionError, match=r"^json_parse_error$"):
        extract_json(b'{"x": "\\ud800"}')


@pytest.mark.parametrize(
    "token", ["1e-400", "9007199254740993.0", "1e400", "1e9999", "-0", "1.2300", "1E+004"]
)
def test_number_token_precision_regression(token):
    text, sections = extract_json(('{"x":' + token + "}").encode())
    assert sections == [{"heading": "x", "level": 1, "text": token}]
    assert text == "x\n" + token


def test_nested_numbers_remain_numbers_and_match_decimal_parse():
    from decimal import Decimal

    raw = b'{"values":[0.1,1e-400,9007199254740993.0,"1e-400",{"limit":1e400}]}'
    text, sections = extract_json(raw)
    expected = '[0.1, 1e-400, 9007199254740993.0, "1e-400", {"limit": 1e400}]'
    assert sections[0]["text"] == expected
    assert text == "values\n" + expected
    original = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
    saved = {
        s["heading"]: json.loads(s["text"], parse_float=Decimal, parse_int=Decimal)
        for s in sections
    }
    assert original == saved
    assert isinstance(saved["values"][1], Decimal)
    assert isinstance(saved["values"][3], str)
