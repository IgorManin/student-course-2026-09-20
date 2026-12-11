"""Bounded page rendering and Russian OCR from verified PDF bytes."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

DPI = 300
TIMEOUT = 60


class OCRError(ValueError):
    pass


def _run(args: list[str], page: int | None = None) -> str:
    location = f"page={page}" if page is not None else "image=png"
    try:
        # Arguments are fixed by this module; paths are generated inside TemporaryDirectory.
        result = subprocess.run(  # noqa: S603
            args, capture_output=True, timeout=TIMEOUT, check=True
        )
        return result.stdout.decode("utf-8")
    except subprocess.TimeoutExpired as exc:
        raise OCRError(f"ocr_timeout: {location}") from exc
    except (OSError, subprocess.CalledProcessError, UnicodeError) as exc:
        raise OCRError(f"ocr_process_error: {location}") from exc


def recognize_page(raw: bytes, page: int) -> dict[str, object]:
    try:
        return _recognize_page(raw, page)
    except OSError as exc:
        raise OCRError(f"ocr_process_error: page={page}") from exc


def _recognize_page(raw: bytes, page: int) -> dict[str, object]:
    with TemporaryDirectory(prefix="pdf-ocr-") as directory:
        root = Path(directory)
        pdf = root / "source.pdf"
        pdf.write_bytes(raw)
        prefix = root / "page"
        _run(
            [
                "pdftoppm",
                "-f",
                str(page),
                "-l",
                str(page),
                "-singlefile",
                "-r",
                str(DPI),
                "-png",
                str(pdf),
                str(prefix),
            ],
            page,
        )
        content = _run(
            ["tesseract", str(prefix) + ".png", "stdout", "-l", "rus", "--psm", "3"], page
        )
        if not content.strip():
            raise OCRError(f"ocr_no_text: page={page}")
        version = _run(["tesseract", "--version"], page).splitlines()[0]
        return {
            "text": content.rstrip("\r\n"),
            "extraction_method": "ocr",
            "ocr_engine": "tesseract",
            "ocr_engine_version": version,
            "ocr_language": "rus",
            "render_dpi": DPI,
            "quality_review_required": True,
        }
