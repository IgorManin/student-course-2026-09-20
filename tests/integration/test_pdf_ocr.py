"""Real OCR and controlled R-C6 are deliberately separate experiments."""

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from pypdf import PdfReader, PdfWriter
from sqlalchemy import select

from app import ingest
from app.models import KBChunk, KBDocument
from app.services import markdown_ingestion as ingestion
from app.services.answering import answer
from app.services.chunking import chunk_document, metadata_from_document
from app.services.indexing import IndexingError
from app.services.pdf_ocr import OCRError
from app.services.retrieval import AccessContext, RetrievalFilters, retrieve
from tests.integration.test_answering import ControlledClient
from tests.integration.test_indexing import NOW, FakeEmbedder, factory, index, rows
from tests.integration.test_markdown_ingestion import LEGACY_MANIFEST
from tests.unit.test_pdf_ingestion import SCAN, SOURCE, small_pdf


async def cli(manifest, filename, *options):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.ingest",
        "--manifest",
        str(manifest),
        "--file",
        filename,
        *options,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode in (0, 2), stderr.decode()
    return process.returncode, json.loads(stdout)


FIXTURE = json.loads(Path("data/course_pack/fixtures/ocr.json").read_text())


def manifest_for(tmp_path, raw, *, published=True):
    (tmp_path / "test.pdf").write_bytes(raw)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "file": "test.pdf",
                    "source_id": "ocr-test",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "status": "published" if published else "quarantine",
                    "scope": "all" if published else None,
                    "valid_from": "2020-01-01T00:00:00Z",
                }
            ]
        )
    )
    return manifest


def controlled(text):
    return {
        "text": text,
        "extraction_method": "ocr",
        "ocr_engine": "controlled_downstream",
        "ocr_engine_version": "test",
        "ocr_language": "rus",
        "render_dpi": 300,
        "quality_review_required": True,
    }


async def load_ocr(session, manifest, *files):
    async with factory(session)() as writer:
        return await ingestion.ingest_markdown(writer, manifest, list(files), pdf_ocr="tesseract")


async def candidates(session):
    return await retrieve(
        "Когда плановый выезд?",
        access_context=AccessContext(),
        filters=RetrievalFilters(as_of=NOW),
        sessions=factory(session),
        embedder=FakeEmbedder(),
    )


async def test_real_scan_cli(session):
    code, report = await cli(
        LEGACY_MANIFEST, "legacy_formats/reglament_vyezda_SCAN.pdf", "--pdf-ocr", "tesseract"
    )
    assert code == 0
    code2, repeat = await cli(
        LEGACY_MANIFEST, "legacy_formats/reglament_vyezda_SCAN.pdf", "--pdf-ocr", "tesseract"
    )
    assert code2 == 0 and repeat["reports"][0]["document_id"] == report["reports"][0]["document_id"]
    assert report["reports"][0]["admitted"] is False
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.status == doc.manifest_status == "quarantine" and doc.access_scope is None
    assert doc.version is doc.valid_from is doc.valid_to is None
    assert "ocr_quality_review_required" in doc.ingestion_reason
    section = doc.sections[0]
    assert section["page"] == 1 and section["quality_review_required"]
    assert section["ocr_language"] == "rus" and section["render_dpi"] == 300
    assert "24 часов" in section["text"] and "в день обращения" in section["text"]
    assert not (await session.scalars(select(KBChunk))).all()
    print("REAL_TESSERACT=" + json.dumps(section, ensure_ascii=False))


async def test_rc6_controlled_downstream(session, tmp_path, monkeypatch):
    manifest = manifest_for(tmp_path, SCAN.read_bytes())
    adapter = Mock(return_value=controlled(FIXTURE["corrupted_text"]))
    monkeypatch.setattr(ingestion, "recognize_page", adapter)
    report = await load_ocr(session, manifest, "test.pdf")
    repeat = await load_ocr(session, manifest, "test.pdf")
    row = report["reports"][0]
    assert row["document_id"] == repeat["reports"][0]["document_id"]
    assert row["admitted"] is False
    doc = await session.get(KBDocument, row["document_id"])
    assert doc.manifest_status == "published" and doc.access_scope == "all"
    assert doc.status == "quarantine" and FIXTURE["corrupted_text"] in doc.text
    from app.services import indexing

    monkeypatch.setattr(indexing, "chunk_document", Mock(side_effect=AssertionError("no chunking")))
    embedder = FakeEmbedder()
    with pytest.raises(IndexingError, match="ocr_quality_review_required"):
        await index(session, doc.id, embedder)
    assert embedder.calls == 0
    assert await rows(session, "SELECT id FROM kb_chunks") == []
    found = await candidates(session)
    assert found == []
    result = await answer("Когда плановый выезд?", found, sessions=factory(session))
    assert not result.found and result.sources == [] and result.reason == "no_evidence"
    assert adapter.call_args.args == (SCAN.read_bytes(), 1)
    print(
        "R_C6="
        + json.dumps(
            {
                "report": report,
                "embedding_calls": embedder.calls,
                "candidates": found,
                "answer": result.model_dump(),
            },
            ensure_ascii=False,
        )
    )


def clean_pdf():
    """Minimal real Cyrillic text layer with explicit glyph-to-Unicode mapping."""
    import io

    from pypdf.generic import DecodedStreamObject, NameObject

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(small_pdf("placeholder"))))
    text = FIXTURE["clean_text"]
    mapping = "\n".join(
        f"<{i:02x}> <{char.encode('utf-16-be').hex()}>" for i, char in enumerate(text, 1)
    )
    cmap = DecodedStreamObject()
    cmap.set_data(
        (
            "/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
            "/CMapName /Test def /CMapType 2 def\n"
            "1 begincodespacerange <00> <ff> endcodespacerange\n"
            f"{len(text)} beginbfchar\n{mapping}\nendbfchar\n"
            "endcmap CMapName currentdict /CMap defineresource pop end end"
        ).encode()
    )
    writer.pages[0]["/Resources"]["/Font"]["/F1"][NameObject("/ToUnicode")] = cmap
    stream = DecodedStreamObject()
    encoded = bytes(range(1, len(text) + 1)).hex()
    stream.set_data(f"BT /F1 12 Tf 20 250 Td <{encoded}> Tj ET".encode())
    writer.pages[0][NameObject("/Contents")] = stream
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


async def test_positive_text_pdf_and_ocr_update_revokes_old_chunks(session, tmp_path, monkeypatch):
    manifest = manifest_for(tmp_path, clean_pdf())
    report = await load_ocr(session, manifest, "test.pdf")
    row = report["reports"][0]
    assert row["admitted"]
    await index(session, row["document_id"], FakeEmbedder())
    found = await candidates(session)
    assert found and FIXTURE["clean_text"] in found[0].text
    result = await answer(
        "Когда плановый выезд?",
        found,
        sessions=factory(session),
        client=ControlledClient(
            {
                "decision": "supported",
                "evidence": [{"chunk_id": found[0].chunk_id, "quote": FIXTURE["clean_text"]}],
            }
        ),
    )
    assert result.found and result.sources and result.text == FIXTURE["clean_text"]
    print("POSITIVE=" + result.model_dump_json())
    manifest_for(tmp_path, SCAN.read_bytes())
    monkeypatch.setattr(
        ingestion, "recognize_page", lambda *a: controlled(FIXTURE["corrupted_text"])
    )
    updated = await load_ocr(session, manifest, "test.pdf")
    assert updated["reports"][0]["document_id"] == row["document_id"]
    assert await candidates(session) == []
    stored = await rows(session, "SELECT status FROM kb_chunks")
    assert stored and all(r["status"] == "quarantine" for r in stored)


async def test_mixed_pages_refs(session, tmp_path):
    import io

    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(small_pdf("Text page"))))
    writer.append(PdfReader(SCAN))
    output = io.BytesIO()
    writer.write(output)
    manifest = manifest_for(tmp_path, output.getvalue())
    report = await load_ocr(session, manifest, "test.pdf")
    doc = await session.get(KBDocument, report["reports"][0]["document_id"])
    assert [s["page"] for s in doc.sections] == [1, 2]
    assert "extraction_method" not in doc.sections[0]
    chunks = chunk_document(doc.text, metadata_from_document(doc))
    for page, text in [(1, "Text page"), (2, "Мастер выезжает в течение 24 часов.")]:
        assert any(
            ref.page == page and text in c.text[ref.start_char : ref.end_char]
            for c in chunks
            for ref in c.section_refs
        )
    print("MIXED_REFS=" + json.dumps([c.model_dump() for c in chunks], ensure_ascii=False))


@pytest.mark.parametrize("reason", ["ocr_no_text", "ocr_timeout", "ocr_process_error"])
async def test_late_failure_cli_continues(session, tmp_path, monkeypatch, capsys, reason):
    manifest = manifest_for(tmp_path, small_pdf("First", None))
    (tmp_path / "good.pdf").write_bytes(SOURCE.read_bytes())
    entries = json.loads(manifest.read_text())
    entries.append({"file": "good.pdf", "sha256": hashlib.sha256(SOURCE.read_bytes()).hexdigest()})
    manifest.write_text(json.dumps(entries))
    monkeypatch.setattr(
        ingestion, "recognize_page", Mock(side_effect=OCRError(f"{reason}: page=2"))
    )
    code = await ingest.run(manifest, ["test.pdf", "good.pdf"], pdf_ocr="tesseract")
    report = json.loads(capsys.readouterr().out)
    assert code == 2 and (report["loaded"], report["failed"], report["incomplete"]) == (1, 1, True)
    assert report["reports"][0]["reason"] == f"{reason}: page=2"
    assert len(await rows(session, "SELECT id FROM kb_documents")) == 1
    print("LATE_FAILURE=" + json.dumps(report))


async def test_failed_update_preserves_text_and_applies_revocation(session, tmp_path, monkeypatch):
    manifest = manifest_for(tmp_path, clean_pdf())
    first = await load_ocr(session, manifest, "test.pdf")
    doc_id = first["reports"][0]["document_id"]
    await index(session, doc_id, FakeEmbedder())
    before = await rows(session, "SELECT id,text,content_hash FROM kb_documents")
    assert await candidates(session)
    manifest_for(tmp_path, small_pdf("First", None), published=False)
    adapter = Mock(side_effect=OCRError("ocr_timeout: page=2"))
    monkeypatch.setattr(ingestion, "recognize_page", adapter)
    failed = await load_ocr(session, manifest, "test.pdf")
    assert failed["reports"][0]["access_restricted"] is True
    assert before == await rows(session, "SELECT id,text,content_hash FROM kb_documents")
    assert await candidates(session) == []
    assert await rows(session, "SELECT status,access_scope FROM kb_documents") == [
        {"status": "quarantine", "access_scope": None}
    ]


async def test_hash_precedes_ocr(session, tmp_path, monkeypatch):
    manifest = manifest_for(tmp_path, SCAN.read_bytes())
    entries = json.loads(manifest.read_text())
    entries[0]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(entries))
    adapter = Mock(side_effect=AssertionError("OCR must not run"))
    monkeypatch.setattr(ingestion, "recognize_page", adapter)
    report = await load_ocr(session, manifest, "test.pdf")
    assert report["reports"][0]["reason"] == "content_hash_mismatch"
    adapter.assert_not_called()
