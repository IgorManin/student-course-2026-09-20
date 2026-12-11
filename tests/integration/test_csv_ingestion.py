"""CSV through the existing importer/CLI; never publish the legacy fixture."""

import asyncio
import hashlib
import json
import sys

import pytest
from sqlalchemy import func, select

from app.models import KBChunk, KBDocument
from app.services.chunking import chunk_document, metadata_from_document
from tests.integration.test_markdown_ingestion import LEGACY_MANIFEST, load
from tests.unit.test_csv_ingestion import FAQ, PAYMENT


async def test_csv_quarantine_repeat_and_chunk_provenance(session):
    first = await load(session, LEGACY_MANIFEST, "legacy_formats/faq.csv")
    second = await load(session, LEGACY_MANIFEST, "legacy_formats/faq.csv")
    assert first["loaded"] == second["loaded"] == 1
    assert first["failed"] == 0 and not first["incomplete"]
    report = first["reports"][0]
    assert report["admitted"] is False and report["sections"] == 4
    assert report["document_id"] == second["reports"][0]["document_id"]
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 1
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.status == doc.manifest_status == "quarantine"
    assert doc.access_scope is None and doc.version is None
    assert doc.valid_from is None and doc.valid_to is None
    assert doc.sections[2] == PAYMENT
    assert doc.content_hash == hashlib.sha256(FAQ.read_bytes()).hexdigest()
    chunks = chunk_document(doc.text, metadata_from_document(doc))
    payment = next(c for c in chunks if PAYMENT["text"] in c.text)
    ref = next(r for r in payment.section_refs if r.section_index == 2)
    assert ref.section == "оплата"
    assert PAYMENT["text"] in payment.text[ref.start_char : ref.end_char]
    assert payment.status == "quarantine" and payment.access_scope is None
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    print("CSV_PAYMENT=" + json.dumps(doc.sections[2], ensure_ascii=False))


@pytest.mark.parametrize("via_cli", [False, True])
async def test_csv_error_after_valid_rows_does_not_save_partial_document(
    session, tmp_path, via_cli
):
    bad = b'question,answer,section\nq,a,s\nq2,a2,s2\nq3,bad"quote,s3\n'
    (tmp_path / "bad.csv").write_bytes(bad)
    (tmp_path / "good.csv").write_bytes(FAQ.read_bytes())
    entries = [
        {
            "file": name,
            "source_id": name,
            "status": "quarantine",
            "scope": None,
            "sha256": hashlib.sha256((tmp_path / name).read_bytes()).hexdigest(),
        }
        for name in ("bad.csv", "good.csv")
    ]
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(entries))
    if via_cli:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.ingest",
            "--manifest",
            str(manifest),
            "--file",
            "bad.csv",
            "--file",
            "good.csv",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        assert process.returncode == 2, stderr.decode()
        result = json.loads(stdout)
    else:
        result = await load(session, manifest, "bad.csv", "good.csv")
    assert (result["loaded"], result["failed"], result["incomplete"]) == (1, 1, True)
    assert result["reports"][0]["reason"] == "csv_invalid_quotes: row=3"
    assert result["reports"][0]["file"] == "bad.csv"
    assert result["reports"][1]["outcome"] == "loaded"
    docs = (await session.scalars(select(KBDocument))).all()
    assert len(docs) == 1 and docs[0].source_id == "good.csv"
    assert len(docs[0].sections) == 4 and docs[0].sections[2] == PAYMENT
    print("CSV_MIXED=" + json.dumps(result, ensure_ascii=False))


async def test_csv_hash_checked_before_parser(session, tmp_path):
    (tmp_path / "bad.csv").write_bytes(b"not a CSV")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"file": "bad.csv", "sha256": "0" * 64}]))
    result = await load(session, manifest, "bad.csv")
    assert result["reports"][0]["reason"] == "content_hash_mismatch"
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 0
