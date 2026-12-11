"""OCR of a titled two-column table; never infer a price from a neighboring row."""

import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

from app.services.pdf_ocr import OCRError, _run


@dataclass(frozen=True)
class Word:
    text: str
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width


def recognize_image(raw: bytes) -> tuple[str, str]:
    try:
        with TemporaryDirectory(prefix="png-ocr-") as directory:
            path = Path(directory) / "source.png"
            path.write_bytes(raw)
            tsv = _run(["tesseract", str(path), "stdout", "-l", "rus", "--psm", "3", "tsv"])
            version = _run(["tesseract", "--version"]).splitlines()[0]
            return tsv, version
    except (OSError, IndexError) as exc:
        raise OCRError("ocr_process_error: image=png") from exc


def _lines(tsv: str) -> list[list[Word]]:
    groups: dict[tuple[int, ...], list[Word]] = defaultdict(list)
    try:
        for row in csv.DictReader(io.StringIO(tsv), delimiter="\t"):
            if row["level"] != "5" or not row["text"].strip():
                continue
            key = tuple(int(row[k]) for k in ("page_num", "block_num", "par_num", "line_num"))
            if key[0] != 1:
                raise ValueError("multiple_images")
            word = Word(row["text"], *(int(row[k]) for k in ("left", "top", "width", "height")))
            if min(word.left, word.top) < 0 or min(word.width, word.height) <= 0:
                raise ValueError("invalid_box")
            groups[key].append(word)
    except (KeyError, TypeError, ValueError, AttributeError, csv.Error) as exc:
        raise OCRError("png_table_structure_error") from exc
    if not groups:
        raise OCRError("ocr_no_text: image=png")
    lines = sorted(groups.values(), key=lambda words: min(w.top for w in words))
    previous_bottom = -1
    for words in lines:
        words.sort(key=lambda w: w.left)
        top, bottom = min(w.top for w in words), max(w.top + w.height for w in words)
        if top < previous_bottom or max(w.top for w in words) >= min(
            w.top + w.height for w in words
        ):
            raise OCRError("png_table_structure_error")
        if any(a.right > b.left for a, b in pairwise(words)):
            raise OCRError("png_table_structure_error")
        previous_bottom = bottom
    return lines


def table_sections(tsv: str, version: str) -> list[dict[str, object]]:
    lines = _lines(tsv)
    if len(lines) < 3 or len(lines[1]) < 2:
        raise OCRError("png_table_structure_error")
    header = lines[1]
    gaps = [(header[i].left - header[i - 1].right, i) for i in range(1, len(header))]
    gaps.sort(reverse=True)
    gap, position = gaps[0]
    if gap <= 0 or (len(gaps) > 1 and gap <= 2 * gaps[1][0]):
        raise OCRError("png_table_structure_error")
    # Price cells are aligned with the price header, not with the midpoint
    # of the header gutter. Glyph-height tolerance scales with the image.
    price_left = header[position].left
    price_right = header[-1].right
    tolerance = min(w.height for w in header[position:]) / 2
    labels = [
        " ".join(w.text for w in header[:position]),
        " ".join(w.text for w in header[position:]),
    ]
    if any(not any(c.isalpha() for c in label) for label in labels):
        raise OCRError("png_table_structure_error")
    provenance: dict[str, object] = {
        "extraction_method": "ocr",
        "ocr_engine": "tesseract",
        "ocr_engine_version": version,
        "ocr_language": "rus",
        "ocr_psm": 3,
        "quality_review_required": True,
    }
    sections: list[dict[str, object]] = [
        {
            **provenance,
            "heading": " ".join(w.text for w in lines[0]),
            "level": 1,
            "text": " | ".join(labels),
            "table_row": 1,
            "column_headers": labels,
        }
    ]
    for number, words in enumerate(lines[2:], 2):
        boundary = next(
            (i for i, word in enumerate(words) if word.left >= price_left - tolerance),
            len(words),
        )
        service_words, price_words = words[:boundary], words[boundary:]
        if price_words:
            if (
                not service_words
                or price_words[0].left > price_right + tolerance
                or service_words[-1].right >= price_words[0].left
            ):
                raise OCRError("png_table_structure_error")
        elif service_words[-1].right > price_left - tolerance:
            # A word intrudes into the price column: do not guess a missing cell.
            raise OCRError("png_table_structure_error")
        service = " ".join(w.text for w in service_words)
        price = " ".join(w.text for w in price_words)
        if not service or not any(c.isalpha() for c in service):
            raise OCRError("png_table_structure_error")
        if price and not re.fullmatch(r"\d+(?:[.,]\d+)?", price):
            raise OCRError("png_table_structure_error")
        sections.append(
            {
                **provenance,
                "heading": service,
                "level": 2,
                "text": f"{labels[0]}: {service}\n{labels[1]}: {price or '[не распознано]'}",
                "table_row": number,
                "missing_price": not bool(price),
                "ocr_bbox": [
                    min(w.left for w in words),
                    min(w.top for w in words),
                    max(w.right for w in words),
                    max(w.top + w.height for w in words),
                ],
            }
        )
    return sections
