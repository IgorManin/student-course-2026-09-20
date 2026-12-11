"""Real TSV and controlled missing-cell/geometry experiments are separate."""

import csv
import io
import subprocess
from pathlib import Path

import pytest

from app.services import png_ocr
from app.services.pdf_ocr import OCRError

SOURCE = Path("data/course_pack/fixtures/legacy_formats/tarify_tablica.png")
PAIRS = [
    ("Замена смесителя", "2500"),
    ("Устранение течи", "1800"),
    ("Прочистка засора", "2200"),
    ("Установка унитаза", "3500"),
    ("Замена труб (стояк)", "12000"),
    ("Ремонт бачка", "1500"),
    ("Установка водонагревателя", "4500"),
    ("Замена радиатора", "8000"),
    ("Замена розетки", "900"),
    ("Ремонт проводки", "6000"),
    ("Установка люстры", "1800"),
    ("Замена автомата", "1400"),
]


@pytest.fixture(scope="session", name="real_tsv")
def png_tsv():
    return png_ocr.recognize_image(SOURCE.read_bytes())


def edit_tsv(tsv, *, missing=False, ambiguous=False, scale=1):
    reader = csv.DictReader(io.StringIO(tsv), delimiter="\t")
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=reader.fieldnames, delimiter="\t")
    writer.writeheader()
    for row in reader:
        if row["text"] == "2500":
            if missing:
                continue
            if ambiguous:
                row["top"] = str(int(row["top"]) + 20)
        for name in ("left", "top", "width", "height"):
            row[name] = str(int(row[name]) * scale)
        writer.writerow(row)
    return output.getvalue()


def test_real_tsv_preserves_pairs(real_tsv):
    sections = png_ocr.table_sections(*real_tsv)
    assert sections[0]["heading"] == "Тарифы (выдержка)"
    assert sections[0]["column_headers"] == ["Услуга", "Цена Р"]
    assert len(sections) == 13
    for number, (section, (service, price)) in enumerate(zip(sections[1:], PAIRS, strict=True), 2):
        assert section["text"] == f"Услуга: {service}\nЦена Р: {price}"
        assert section["table_row"] == number and not section["missing_price"]
    # Coordinates are inferred, not tied to the fixture's pixels.
    scaled = png_ocr.table_sections(edit_tsv(real_tsv[0], scale=2), real_tsv[1])
    assert [s["text"] for s in scaled] == [s["text"] for s in sections]


def test_controlled_missing_price_does_not_shift(real_tsv):
    tsv, version = real_tsv
    sections = png_ocr.table_sections(edit_tsv(tsv, missing=True), version)
    assert sections[1]["missing_price"] is True
    assert sections[1]["text"] == "Услуга: Замена смесителя\nЦена Р: [не распознано]"
    for section, (service, price) in zip(sections[2:], PAIRS[1:], strict=True):
        assert section["text"] == f"Услуга: {service}\nЦена Р: {price}"
    print("CONTROLLED_MISSING=" + str([s["text"] for s in sections[1:3]]))


def test_ambiguous_geometry(real_tsv):
    with pytest.raises(OCRError, match="png_table_structure_error"):
        png_ocr.table_sections(edit_tsv(real_tsv[0], ambiguous=True), real_tsv[1])


@pytest.mark.parametrize("failure", ["timeout", "process", "success"])
def test_process_cleanup_and_arguments(monkeypatch, failure):
    from app.services import pdf_ocr

    directories = []

    def run(args, **kwargs):
        if "--version" in args:
            return subprocess.CompletedProcess(args, 0, b"tesseract test\n")
        path = Path(args[1])
        directories.append(path.parent)
        assert path.read_bytes() == b"verified"
        assert args[2:] == ["stdout", "-l", "rus", "--psm", "3", "tsv"]
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 60)
        if failure == "process":
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, b"tsv")

    monkeypatch.setattr(pdf_ocr.subprocess, "run", run)
    if failure == "success":
        assert png_ocr.recognize_image(b"verified") == ("tsv", "tesseract test")
    else:
        with pytest.raises(OCRError, match=r"ocr_.*: image=png"):
            png_ocr.recognize_image(b"verified")
    assert directories and all(not d.exists() for d in directories)


def test_data_driven_names_prices_and_row_count(real_tsv):
    reader = csv.DictReader(io.StringIO(real_tsv[0]), delimiter="\t")
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=reader.fieldnames, delimiter="\t")
    writer.writeheader()
    for row in reader:
        if row["level"] != "5":
            continue
        if int(row["top"]) > 170:
            continue
        row["text"] = {"Замена": "Монтаж", "2500": "777"}.get(row["text"], row["text"])
        writer.writerow(row)
    sections = png_ocr.table_sections(output.getvalue(), real_tsv[1])
    assert len(sections) == 3
    assert sections[1]["text"] == "Услуга: Монтаж смесителя\nЦена Р: 777"
    assert sections[2]["text"] == "Услуга: Устранение течи\nЦена Р: 1800"


def test_missing_header_is_not_mistaken_for_first_service(real_tsv):
    reader = csv.DictReader(io.StringIO(real_tsv[0]), delimiter="\t")
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=reader.fieldnames, delimiter="\t")
    writer.writeheader()
    for row in reader:
        if row["text"] not in {"Услуга", "Цена", "Р"}:
            writer.writerow(row)
    with pytest.raises(OCRError, match="png_table_structure_error"):
        png_ocr.table_sections(output.getvalue(), real_tsv[1])


def review_tsv(*, scale=1, missing=False, ambiguous=False, number_in_name=False):
    lines = [
        [("Тарифы", (40, 40, 240, 20))],
        [("Услуга", (40, 80, 65, 20)), ("Цена", (530, 80, 65, 20))],
        [("Установка", (40, 120, 100, 20)), ("водонагревателя", (150, 120, 350, 20))],
    ]
    if number_in_name:
        lines[2] = [
            ("Установка", (40, 120, 100, 20)),
            ("модели", (150, 120, 100, 20)),
            ("2500", (260, 120, 60, 20)),
        ]
    elif not missing:
        lines[2].append(("2500", (530, 145 if ambiguous else 120, 50, 20)))
    if missing:
        lines.append([("Ремонт", (40, 160, 100, 20)), ("1800", (530, 160, 50, 20))])
    output = io.StringIO()
    writer = csv.writer(output, delimiter="\t")
    writer.writerow(
        [
            "level",
            "page_num",
            "block_num",
            "par_num",
            "line_num",
            "word_num",
            "left",
            "top",
            "width",
            "height",
            "conf",
            "text",
        ]
    )
    for line, words in enumerate(lines, 1):
        for word, (text, coords) in enumerate(words, 1):
            writer.writerow([5, 1, 1, 1, line, word, *(int(v * scale) for v in coords), 99, text])
    return output.getvalue()


@pytest.mark.parametrize("scale", [1, 2, 0.5])
def test_review_long_service_geometry(scale):
    sections = png_ocr.table_sections(review_tsv(scale=scale), "controlled")
    assert len(sections) == 2
    assert sections[1]["heading"] == "Установка водонагревателя"
    assert sections[1]["text"] == "Услуга: Установка водонагревателя\nЦена: 2500"
    assert sections[1]["missing_price"] is False


def test_review_long_service_without_price():
    sections = png_ocr.table_sections(review_tsv(missing=True), "controlled")
    assert sections[1]["text"] == "Услуга: Установка водонагревателя\nЦена: [не распознано]"
    assert sections[1]["missing_price"] is True
    assert sections[2]["text"] == "Услуга: Ремонт\nЦена: 1800"
    assert sections[2]["missing_price"] is False


def test_review_number_in_name_is_not_price():
    sections = png_ocr.table_sections(review_tsv(number_in_name=True), "controlled")
    assert sections[1]["heading"] == "Установка модели 2500"
    assert sections[1]["missing_price"] is True


def test_review_vertical_ambiguity_still_rejected():
    with pytest.raises(OCRError, match="png_table_structure_error"):
        png_ocr.table_sections(review_tsv(ambiguous=True), "controlled")
