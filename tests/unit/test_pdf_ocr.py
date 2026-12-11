"""OCR process failures retain page provenance and clean temporary files."""

import subprocess
from pathlib import Path

import pytest

from app.services import pdf_ocr
from app.services.markdown_ingestion import IngestionError, extract_pdf
from tests.unit.test_pdf_ingestion import small_pdf


@pytest.mark.parametrize("failure", ["empty", "timeout", "process"])
def test_cleanup_on_failure(monkeypatch, failure):
    paths = []

    def run(args, **kwargs):
        if args[0] == "pdftoppm":
            paths.append(Path(args[-1]).parent)
            assert (paths[-1] / "source.pdf").read_bytes() == b"verified"
            assert args[1:5] == ["-f", "2", "-l", "2"]
            return subprocess.CompletedProcess(args, 0, b"")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 60)
        if failure == "process":
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, b" \n")

    monkeypatch.setattr(pdf_ocr.subprocess, "run", run)
    reason = {"empty": "ocr_no_text", "timeout": "ocr_timeout", "process": "ocr_process_error"}[
        failure
    ]
    with pytest.raises(pdf_ocr.OCRError, match=reason + ": page=2"):
        pdf_ocr.recognize_page(b"verified", 2)
    assert paths and all(not p.exists() for p in paths)


def test_cleanup_success_and_russian_parameters(monkeypatch):
    paths = []

    def run(args, **kwargs):
        if args[0] == "pdftoppm":
            paths.append(Path(args[-1]).parent)
            return subprocess.CompletedProcess(args, 0, b"")
        if "--version" in args:
            return subprocess.CompletedProcess(args, 0, b"tesseract test\n")
        assert args[-4:] == ["-l", "rus", "--psm", "3"]
        return subprocess.CompletedProcess(args, 0, "24 часов.\n\n".encode())

    monkeypatch.setattr(pdf_ocr.subprocess, "run", run)
    result = pdf_ocr.recognize_page(b"verified", 1)
    assert result["text"] == "24 часов."
    assert result["quality_review_required"] is True
    assert all(not p.exists() for p in paths)


def test_off_never_calls_ocr(monkeypatch):
    from app.services import markdown_ingestion as ingestion

    monkeypatch.setattr(ingestion, "recognize_page", lambda *a: pytest.fail("OCR called"))
    with pytest.raises(IngestionError, match="pdf_no_text: page=2"):
        extract_pdf(small_pdf("Text", None))
