"""M5.1: отклонение строк и конфликтов до записи в БД."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.reference_import import ImportFormatError, Kind, prepare_batch


def test_dirty_fixture_without_using_expected_fields(tmp_path: Path) -> None:
    fixture = Path("data/course_pack/fixtures/dirty_imports.json")
    original = fixture.read_bytes()
    rows = json.loads(original)
    source = tmp_path / "price.json"
    source.write_text(json.dumps([item["row"] for item in rows]))
    batch = prepare_batch("price", source)
    report = batch.report()
    assert [issue.reason for issue in batch.issues] == [
        "missing_price",
        "negative_price",
        "invalid_active",
    ]
    assert [(issue.key, issue.row, issue.source) for issue in batch.issues] == [
        ("D-1", 1, str(source)),
        ("D-2", 2, str(source)),
        ("D-3", 3, str(source)),
    ]
    assert report["loaded"] == 1 and report["skipped"] == 3 and report["incomplete"]
    assert batch.values[0]["code"] == "D-4"
    assert batch.values[0]["active"] is False
    assert fixture.read_bytes() == original


@pytest.mark.parametrize(
    "value,reason",
    [
        (None, "missing_price"),
        ("", "missing_price"),
        (" ", "missing_price"),
        (True, "invalid_price"),
        ("NaN", "invalid_price"),
        ("Infinity", "invalid_price"),
        (-1, "negative_price"),
        ("0.001", "price_precision"),
        ("1000000000000", "price_out_of_range"),
    ],
)
def test_bad_prices_never_become_zero(tmp_path: Path, value: object, reason: str) -> None:
    source = tmp_path / "price.json"
    source.write_text(json.dumps([{"code": "BAD", "price": value, "active": False}]))
    batch = prepare_batch("price", source)
    assert not batch.values
    assert batch.issues[0].reason == reason


def test_identical_duplicates_are_not_conflicts(tmp_path: Path) -> None:
    source = tmp_path / "zones.json"
    source.write_text(
        json.dumps(
            [
                {"district": "  ПРИМОРСКИЙ  ", "active": True},
                {"district": "приморский", "active": "1"},
            ]
        )
    )
    batch = prepare_batch("zones", source)
    assert len(batch.values) == 1
    assert batch.values[0]["district"] == "приморский"
    assert batch.issues[0].reason == "duplicate_row"
    assert not batch.report()["incomplete"]


@pytest.mark.parametrize("raw", ["{", "{}"])
def test_malformed_file_aborts_import(tmp_path: Path, raw: str) -> None:
    source = tmp_path / "price.json"
    source.write_text(raw)
    with pytest.raises(ImportFormatError):
        prepare_batch("price", source)


@pytest.mark.parametrize(
    "kind,field",
    [
        ("price", "code"),
        ("price", "name"),
        ("price", "unit"),
        ("price", "category"),
        ("price", "version"),
        ("clients", "name"),
        ("clients", "phone"),
        ("clients", "access_identity"),
        ("zones", "district"),
        ("zones", "note"),
        ("zones", "version"),
    ],
)
def test_nul_rejected_in_required_and_optional_text(tmp_path: Path, kind: Kind, field: str) -> None:
    rows = {
        "price": {"code": "P", "name": "Работа", "unit": "услуга", "price": 900, "active": True},
        "clients": {"client_id": 7, "name": "Клиент", "phone": "+7 921 000-00-07"},
        "zones": {"district": "Приморский", "active": True},
    }
    source = tmp_path / f"{kind}.json"
    source.write_text(json.dumps([{**rows[kind], field: "bad\u0000text"}]))
    original = source.read_bytes()
    batch = prepare_batch(kind, source)
    assert not batch.values
    assert batch.issues[0].reason == f"nul_in_{field}"
    assert source.read_bytes() == original
