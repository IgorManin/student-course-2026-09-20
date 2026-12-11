"""XLSX via common importer and CLI, isolated PostgreSQL fixtures only."""

import asyncio
import hashlib
import json
import sys

import pytest
from sqlalchemy import func, select

from app.models import KBChunk, KBDocument
from app.services.chunking import chunk_document, metadata_from_document
from tests.integration.test_markdown_ingestion import LEGACY_MANIFEST, load
from tests.unit.test_xlsx_ingestion import EXPECTED, ROWS, SLA, workbook_bytes


async def cli(manifest, *files):
    args = [sys.executable, "-m", "app.ingest", "--manifest", str(manifest)]
    for filename in files:
        args.extend(["--file", filename])
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await process.communicate()
    assert process.returncode in (0, 2), stderr.decode()
    return process.returncode, json.loads(stdout)


async def test_real_xlsx_cli_repeat_quarantine_and_chunk_references(session):
    code, first = await cli(LEGACY_MANIFEST, "legacy_formats/reglament_SLA.xlsx")
    repeat_code, second = await cli(LEGACY_MANIFEST, "legacy_formats/reglament_SLA.xlsx")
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
    assert doc.content_hash == hashlib.sha256(SLA.read_bytes()).hexdigest()
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    chunks = chunk_document(doc.text, metadata_from_document(doc))
    for index, section in enumerate(EXPECTED):
        chunk, ref = next(
            (chunk, ref)
            for chunk in chunks
            for ref in chunk.section_refs
            if ref.section_index == index
        )
        assert ref.section == section["heading"]
        assert section["text"] in chunk.text[ref.start_char : ref.end_char]
        assert chunk.status == "quarantine" and chunk.access_scope is None
        if index == 0:
            print("XLSX_NORMAL=" + json.dumps(doc.sections[0], ensure_ascii=False))
            print("XLSX_REF=" + ref.model_dump_json())


@pytest.mark.parametrize("via_cli", [False, True])
@pytest.mark.parametrize("broken", ["formula", "unreadable"])
async def test_bad_xlsx_does_not_save_partial_or_stop_batch(session, tmp_path, via_cli, broken):
    bad = (
        workbook_bytes([ROWS[0], ["Срочная", "=1+1", "в день", "авария"]])
        if broken == "formula"
        else b"not an xlsx"
    )
    (tmp_path / "bad.xlsx").write_bytes(bad)
    (tmp_path / "good.xlsx").write_bytes(SLA.read_bytes())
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
                for name in ("bad.xlsx", "good.xlsx")
            ]
        )
    )
    if via_cli:
        code, result = await cli(manifest, "bad.xlsx", "good.xlsx")
        assert code == 2
    else:
        result = await load(session, manifest, "bad.xlsx", "good.xlsx")
    assert (result["loaded"], result["failed"], result["incomplete"]) == (1, 1, True)
    expected_error = (
        "xlsx_formula: sheet=SLA; cell=B3" if broken == "formula" else "xlsx_parse_error"
    )
    assert result["reports"][0]["reason"] == expected_error
    assert result["reports"][1]["outcome"] == "loaded"
    docs = (await session.scalars(select(KBDocument))).all()
    assert len(docs) == 1 and docs[0].source_id == "good.xlsx"
    assert docs[0].sections == EXPECTED
    print("XLSX_MIXED=" + json.dumps(result, ensure_ascii=False))


async def test_xlsx_hash_before_parser(session, tmp_path):
    (tmp_path / "bad.xlsx").write_bytes(b"not an xlsx")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"file": "bad.xlsx", "sha256": "0" * 64}]))
    result = await load(session, manifest, "bad.xlsx")
    assert result["reports"][0]["reason"] == "content_hash_mismatch"
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 0
