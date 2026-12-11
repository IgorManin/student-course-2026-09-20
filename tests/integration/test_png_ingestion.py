"""PNG via CLI, actual PostgreSQL text and the existing OCR indexing barrier."""

import hashlib
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import func, select

from app import ingest
from app.models import KBChunk, KBDocument
from app.services import indexing
from app.services import markdown_ingestion as ingestion
from app.services.chunking import chunk_document, metadata_from_document
from app.services.pdf_ocr import OCRError
from tests.integration.test_indexing import FakeEmbedder, index
from tests.integration.test_markdown_ingestion import LEGACY_MANIFEST, load
from tests.integration.test_xlsx_ingestion import cli
from tests.unit.test_png_ingestion import PAIRS, SOURCE, edit_tsv, png_tsv  # noqa: F401


async def test_real_png_cli_and_refs(session):
    code, first = await cli(LEGACY_MANIFEST, "legacy_formats/tarify_tablica.png")
    again_code, again = await cli(LEGACY_MANIFEST, "legacy_formats/tarify_tablica.png")
    assert code == again_code == 0
    assert first["reports"][0]["document_id"] == again["reports"][0]["document_id"]
    assert first["reports"][0]["admitted"] is False
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.status == doc.manifest_status == "quarantine"
    assert doc.access_scope is doc.version is doc.valid_from is doc.valid_to is None
    assert len(doc.sections) == 13
    assert [s["heading"] for s in doc.sections[1:]] == [name for name, price in PAIRS]
    for s, (name, price) in zip(doc.sections[1:], PAIRS, strict=True):
        assert s["text"] == f"Услуга: {name}\nЦена Р: {price}"
    for s in doc.sections:
        assert s["quality_review_required"] is True and s["ocr_psm"] == 3
        assert s["ocr_language"] == "rus" and s["ocr_engine_version"].startswith("tesseract ")
        assert "page" not in s and "render_dpi" not in s
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    chunks = chunk_document(doc.text, metadata_from_document(doc))
    for name, price in PAIRS[:2]:
        c, ref = next(
            (c, r) for c in chunks for r in c.section_refs if r.section.endswith(" / " + name)
        )
        span = c.text[ref.start_char : ref.end_char]
        assert f"Услуга: {name}\nЦена Р: {price}" in span and ref.page is None
        print("PNG_REF=" + json.dumps({"ref": ref.model_dump(), "slice": span}, ensure_ascii=False))
    print("PNG_HEADER=" + json.dumps(doc.sections[0], ensure_ascii=False))


def manifest_for(tmp_path, raw, *, digest=None):
    (tmp_path / "test.png").write_bytes(raw)
    (tmp_path / "good.md").write_text("# Good\nNext file")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "file": "test.png",
                    "source_id": "png",
                    "status": "published",
                    "scope": "all",
                    "valid_from": "2020-01-01T00:00:00Z",
                    "sha256": digest or hashlib.sha256(raw).hexdigest(),
                },
                {
                    "file": "good.md",
                    "sha256": hashlib.sha256((tmp_path / "good.md").read_bytes()).hexdigest(),
                },
            ]
        )
    )
    return manifest


async def test_permissive_manifest_cannot_index(session, tmp_path, monkeypatch):
    result = await load(session, manifest_for(tmp_path, SOURCE.read_bytes()), "test.png")
    assert result["reports"][0]["admitted"] is False
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.manifest_status == "published" and doc.access_scope == "all"
    assert doc.status == "quarantine"
    monkeypatch.setattr(indexing, "chunk_document", Mock(side_effect=AssertionError("no chunking")))
    embedder = FakeEmbedder()
    with pytest.raises(indexing.IndexingError, match="ocr_quality_review_required"):
        await index(session, doc.id, embedder)
    assert embedder.calls == 0
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    print("PNG_GATE=admitted:false, chunking:0, embeddings:0, chunks:0")


async def test_missing_price_report(session, tmp_path, monkeypatch, real_tsv):
    monkeypatch.setattr(
        ingestion, "recognize_image", lambda raw: (edit_tsv(real_tsv[0], missing=True), real_tsv[1])
    )
    result = await load(session, manifest_for(tmp_path, SOURCE.read_bytes()), "test.png")
    assert "ocr_missing_price: rows=2" in result["reports"][0]["reason"]
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.sections[1]["missing_price"] is True
    for s, (name, price) in zip(doc.sections[2:], PAIRS[1:], strict=True):
        assert s["text"] == f"Услуга: {name}\nЦена Р: {price}"
    print("PNG_MISSING_REPORT=" + json.dumps(result, ensure_ascii=False))


@pytest.mark.parametrize("failure", ["empty", "timeout", "geometry"])
async def test_controlled_error_continues(
    session, tmp_path, monkeypatch, capsys, real_tsv, failure
):
    if failure == "timeout":
        adapter = Mock(side_effect=OCRError("ocr_timeout: image=png"))
        reason = "ocr_timeout: image=png"
    else:
        tsv = "" if failure == "empty" else edit_tsv(real_tsv[0], ambiguous=True)
        adapter = Mock(return_value=(tsv, real_tsv[1]))
        reason = "ocr_no_text: image=png" if failure == "empty" else "png_table_structure_error"
    monkeypatch.setattr(ingestion, "recognize_image", adapter)
    code = await ingest.run(manifest_for(tmp_path, SOURCE.read_bytes()), ["test.png", "good.md"])
    report = json.loads(capsys.readouterr().out)
    assert code == 2 and (report["loaded"], report["failed"], report["incomplete"]) == (1, 1, True)
    assert report["reports"][0]["reason"] == reason
    docs = (await session.scalars(select(KBDocument))).all()
    assert len(docs) == 1 and docs[0].filename.endswith("good.md")


@pytest.mark.parametrize("raw", [b"broken", b"\x89PNG\r\n\x1a\nbroken"])
async def test_corrupt_png_cli_continues(session, tmp_path, raw):
    code, report = await cli(manifest_for(tmp_path, raw), "test.png", "good.md")
    assert code == 2 and (report["loaded"], report["failed"], report["incomplete"]) == (1, 1, True)
    assert report["reports"][0]["reason"] in {"png_parse_error", "ocr_process_error: image=png"}
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.filename.endswith("good.md")


async def test_hash_before_ocr(session, tmp_path, monkeypatch):
    adapter = Mock(side_effect=AssertionError("OCR must not run"))
    monkeypatch.setattr(ingestion, "recognize_image", adapter)
    result = await load(
        session, manifest_for(tmp_path, SOURCE.read_bytes(), digest="0" * 64), "test.png"
    )
    assert result["reports"][0]["reason"] == "content_hash_mismatch"
    adapter.assert_not_called()
