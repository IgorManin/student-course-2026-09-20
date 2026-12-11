"""PDF through the common CLI, quarantine policy and real chunk provenance."""

import hashlib
import json

import pytest
from sqlalchemy import func, select

from app.models import KBChunk, KBDocument
from app.services.chunking import chunk_document, metadata_from_document
from tests.integration.test_markdown_ingestion import LEGACY_MANIFEST, load
from tests.integration.test_xlsx_ingestion import cli
from tests.unit.test_pdf_ingestion import (
    BROKEN,
    EXPECTED,
    PAGE_TEXT,
    SCAN,
    SENTENCES,
    SOURCE,
    small_pdf,
)


async def test_real_pdf_cli_repeat_and_page_reference(session):
    code, first = await cli(LEGACY_MANIFEST, "legacy_formats/garantia_usloviya.pdf")
    repeat_code, second = await cli(LEGACY_MANIFEST, "legacy_formats/garantia_usloviya.pdf")
    assert code == repeat_code == 0
    assert first["loaded"] == second["loaded"] == 1
    assert first["failed"] == 0 and not first["incomplete"]
    assert first["reports"][0]["admitted"] is False
    assert first["reports"][0]["document_id"] == second["reports"][0]["document_id"]
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 1
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.sections == EXPECTED and doc.text == "Страница 1\n" + PAGE_TEXT
    assert doc.status == doc.manifest_status == "quarantine"
    assert doc.access_scope is None and doc.version is None
    assert doc.valid_from is None and doc.valid_to is None
    assert doc.content_hash == hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    chunks = chunk_document(doc.text, metadata_from_document(doc))
    chunk, ref = next(
        (chunk, ref)
        for chunk in chunks
        for ref in chunk.section_refs
        if ref.page == 1 and "\n".join(SENTENCES[:2]) in chunk.text[ref.start_char : ref.end_char]
    )
    span = chunk.text[ref.start_char : ref.end_char]
    assert PAGE_TEXT in span
    assert ref.section == "Страница 1" and ref.section_index == 0
    assert chunk.status == "quarantine" and chunk.access_scope is None
    print("PDF_QUOTE=" + json.dumps(span, ensure_ascii=False))
    print("PDF_REF=" + ref.model_dump_json())


async def test_real_scan_is_an_error_not_an_empty_document(session):
    code, result = await cli(LEGACY_MANIFEST, "legacy_formats/reglament_vyezda_SCAN.pdf")
    assert code == 2
    assert (result["loaded"], result["failed"], result["incomplete"]) == (0, 1, True)
    assert result["reports"][0]["reason"] == "pdf_no_text: page=1"
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 0
    print("PDF_SCAN=" + json.dumps(result))


@pytest.mark.parametrize("via_cli", [False, True])
@pytest.mark.parametrize(
    "bad,reason",
    [
        (SCAN.read_bytes(), "pdf_no_text: page=1"),
        (small_pdf("First page", None), "pdf_no_text: page=2"),
        (BROKEN, "pdf_parse_error"),
    ],
)
async def test_pdf_error_does_not_save_partial_or_stop_batch(
    session, tmp_path, via_cli, bad, reason
):
    (tmp_path / "bad.pdf").write_bytes(bad)
    (tmp_path / "good.pdf").write_bytes(SOURCE.read_bytes())
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "file": name,
                    "source_id": name,
                    "status": "quarantine",
                    "scope": None,
                    "sha256": hashlib.sha256((tmp_path / name).read_bytes()).hexdigest(),
                }
                for name in ("bad.pdf", "good.pdf")
            ]
        )
    )
    if via_cli:
        code, result = await cli(manifest, "bad.pdf", "good.pdf")
        assert code == 2
    else:
        result = await load(session, manifest, "bad.pdf", "good.pdf")
    assert (result["loaded"], result["failed"], result["incomplete"]) == (1, 1, True)
    assert result["reports"][0]["reason"] == reason
    assert result["reports"][1]["outcome"] == "loaded"
    docs = (await session.scalars(select(KBDocument))).all()
    assert len(docs) == 1 and docs[0].source_id == "good.pdf"
    assert docs[0].sections == EXPECTED
    print("PDF_MIXED=" + json.dumps(result, ensure_ascii=False))


async def test_hash_failure_precedes_pdf_open(session, tmp_path):
    (tmp_path / "bad.pdf").write_bytes(BROKEN)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"file": "bad.pdf", "sha256": "0" * 64}]))
    result = await load(session, manifest, "bad.pdf")
    assert result["reports"][0]["reason"] == "content_hash_mismatch"
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 0
