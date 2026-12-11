"""DOCX through the real CLI and database, with common quarantine policy."""

import hashlib
import json

import pytest
from sqlalchemy import func, select

from app.models import KBChunk, KBDocument
from app.services.chunking import chunk_document, metadata_from_document
from tests.integration.test_markdown_ingestion import LEGACY_MANIFEST, load
from tests.integration.test_xlsx_ingestion import cli
from tests.unit.test_docx_ingestion import EXPECTED, SOURCE, TITLE, corrupt_docx


async def test_real_docx_cli_repeat_and_provenance(session):
    code, first = await cli(LEGACY_MANIFEST, "legacy_formats/zony_i_pravila.docx")
    repeat_code, second = await cli(LEGACY_MANIFEST, "legacy_formats/zony_i_pravila.docx")
    assert code == repeat_code == 0
    assert first["loaded"] == second["loaded"] == 1
    assert first["failed"] == 0 and not first["incomplete"]
    assert first["reports"][0]["admitted"] is False
    assert first["reports"][0]["document_id"] == second["reports"][0]["document_id"]
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 1
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.sections == EXPECTED
    assert doc.status == doc.manifest_status == "quarantine"
    assert doc.access_scope is None and doc.version is None
    assert doc.valid_from is None and doc.valid_to is None
    assert doc.content_hash == hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    chunks = chunk_document(doc.text, metadata_from_document(doc))
    for index in (2, 6):
        chunk, ref = next(
            (chunk, ref)
            for chunk in chunks
            for ref in chunk.section_refs
            if ref.section_index == index
        )
        assert ref.section == f"{TITLE} / {EXPECTED[index]['heading']}"
        assert ref.page is None
        assert EXPECTED[index]["text"] in chunk.text[ref.start_char : ref.end_char]
        assert chunk.status == "quarantine" and chunk.access_scope is None
        print("DOCX_SECTION=" + json.dumps(doc.sections[index], ensure_ascii=False))
        print("DOCX_REF=" + ref.model_dump_json())


@pytest.mark.parametrize("via_cli", [False, True])
async def test_corrupt_docx_with_correct_hash_does_not_stop_batch(session, tmp_path, via_cli):
    (tmp_path / "bad.docx").write_bytes(corrupt_docx())
    (tmp_path / "good.docx").write_bytes(SOURCE.read_bytes())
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
                for name in ("bad.docx", "good.docx")
            ]
        )
    )
    if via_cli:
        code, result = await cli(manifest, "bad.docx", "good.docx")
        assert code == 2
    else:
        result = await load(session, manifest, "bad.docx", "good.docx")
    assert (result["loaded"], result["failed"], result["incomplete"]) == (1, 1, True)
    assert result["reports"][0]["reason"] == "docx_parse_error"
    assert result["reports"][1]["outcome"] == "loaded"
    docs = (await session.scalars(select(KBDocument))).all()
    assert len(docs) == 1 and docs[0].source_id == "good.docx"
    assert docs[0].sections == EXPECTED
    print("DOCX_MIXED=" + json.dumps(result, ensure_ascii=False))


async def test_hash_failure_precedes_docx_open(session, tmp_path):
    (tmp_path / "bad.docx").write_bytes(corrupt_docx())
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"file": "bad.docx", "sha256": "0" * 64}]))
    result = await load(session, manifest, "bad.docx")
    assert result["reports"][0]["reason"] == "content_hash_mismatch"
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 0
