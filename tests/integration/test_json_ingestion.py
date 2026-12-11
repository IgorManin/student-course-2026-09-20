"""Real JSON CLI, M5.3 provenance and a separate controlled R-C8 failure."""

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

from sqlalchemy import func, select

from app import ingest
from app.models import KBChunk, KBDocument
from app.services import markdown_ingestion as ingestion
from app.services.chunking import chunk_document, metadata_from_document
from tests.integration.test_markdown_ingestion import LEGACY_MANIFEST, load
from tests.integration.test_xlsx_ingestion import cli
from tests.unit.test_json_ingestion import EXPECTED, SOURCE

FAILURE = json.loads(Path("data/course_pack/fixtures/ingestion_failure.json").read_bytes())


async def test_real_json_cli_repeat_and_section_refs(session):
    code, first = await cli(LEGACY_MANIFEST, "legacy_formats/api_priema.json")
    again_code, again = await cli(LEGACY_MANIFEST, "legacy_formats/api_priema.json")
    assert code == again_code == 0
    assert first["loaded"] == again["loaded"] == 1
    assert first["failed"] == 0 and not first["incomplete"]
    report = first["reports"][0]
    assert report["admitted"] is False
    assert report["document_id"] == again["reports"][0]["document_id"]
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.sections == EXPECTED
    assert doc.status == doc.manifest_status == "quarantine"
    assert doc.access_scope is doc.version is doc.valid_from is doc.valid_to is None
    assert doc.content_hash == hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    chunks = chunk_document(doc.text, metadata_from_document(doc))
    candidate = next(
        c
        for c in chunks
        if {"endpoint", "method", "required"}.issubset({r.section for r in c.section_refs})
    )
    spans = {r.section: candidate.text[r.start_char : r.end_char] for r in candidate.section_refs}
    assert spans["endpoint"] == 'endpoint\n\n"/requests"'
    assert spans["method"] == 'method\n\n"POST"'
    assert spans["required"] == 'required\n\n["service", "address", "phone"]'
    for name in ("optional", "errors"):
        c, ref = next((c, r) for c in chunks for r in c.section_refs if r.section == name)
        expected = next(s["text"] for s in EXPECTED if s["heading"] == name)
        assert c.text[ref.start_char : ref.end_char] == name + "\n\n" + expected
    assert all(r.page is None for c in chunks for r in c.section_refs)
    print(
        "JSON_SLICES="
        + json.dumps(
            [
                {"ref": r.model_dump(), "slice": c.text[r.start_char : r.end_char]}
                for c in chunks
                for r in c.section_refs
            ],
            ensure_ascii=False,
        )
    )
    print(
        "JSON_DB="
        + json.dumps(
            {"id": doc.id, "status": doc.status, "sections": doc.sections}, ensure_ascii=False
        )
    )


async def test_rc8_controlled_failure(session, monkeypatch, capsys):
    fixture = FAILURE
    raw = SOURCE.read_bytes()
    entries = json.loads(LEGACY_MANIFEST.read_bytes())
    entry = next(e for e in entries if e["file"] == fixture["failed_source"])
    assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 0
    original = ingestion.extract_json

    def controlled(checked_raw):
        assert checked_raw == raw
        assert original(checked_raw)[1] == EXPECTED
        raise ingestion.IngestionError(fixture["exception"])

    wrapper = Mock(side_effect=controlled)
    monkeypatch.setattr(ingestion, "extract_json", wrapper)
    code = await ingest.run(LEGACY_MANIFEST, [fixture["failed_source"], "legacy_formats/faq.md"])
    result = json.loads(capsys.readouterr().out)
    wrapper.assert_called_once_with(raw)
    assert code == 2
    assert (result["loaded"], result["failed"], result["incomplete"]) == (1, 1, True)
    failed, good = result["reports"]
    assert failed["file"] == fixture["failed_source"]
    assert failed["reason"] == fixture["exception"] and failed["outcome"] == "error"
    assert failed["admitted"] is False and failed["access_restricted"] is False
    assert good["outcome"] == "loaded" and good["status"] == "quarantine"
    assert good["admitted"] is False
    assert fixture["expected"]["other_files_continue"] == (good["outcome"] == "loaded")
    assert fixture["expected"]["party_complete"] == (not result["incomplete"])
    docs = (await session.scalars(select(KBDocument))).all()
    assert len(docs) == 1 and docs[0].filename.endswith("legacy_formats/faq.md")
    assert docs[0].status == "quarantine"
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    print("R_C8=" + json.dumps(result, ensure_ascii=False))
    print(
        "R_C8_DB="
        + json.dumps([{"id": d.id, "filename": d.filename, "status": d.status} for d in docs])
    )


def damaged_manifest(tmp_path, digest):
    (tmp_path / "bad.json").write_bytes(b'{"endpoint":')
    (tmp_path / "good.json").write_bytes(SOURCE.read_bytes())
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {"file": "bad.json", "sha256": digest},
                {"file": "good.json", "sha256": hashlib.sha256(SOURCE.read_bytes()).hexdigest()},
            ]
        )
    )
    return manifest


async def test_corrupt_json_cli_continues(session, tmp_path):
    manifest = damaged_manifest(tmp_path, hashlib.sha256(b'{"endpoint":').hexdigest())
    code, result = await cli(manifest, "bad.json", "good.json")
    assert code == 2
    assert (result["loaded"], result["failed"], result["incomplete"]) == (1, 1, True)
    assert result["reports"][0]["reason"] == "json_parse_error"
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.filename.endswith("good.json") and doc.sections == EXPECTED
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    print("JSON_CORRUPT=" + json.dumps(result))


async def test_hash_failure_precedes_parser(session, tmp_path, monkeypatch):
    manifest = damaged_manifest(tmp_path, "0" * 64)
    parser = Mock(side_effect=AssertionError("parser must not run"))
    monkeypatch.setattr(ingestion, "extract_json", parser)
    result = await load(session, manifest, "bad.json")
    assert result["reports"][0]["reason"] == "content_hash_mismatch"
    parser.assert_not_called()
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 0


async def test_exact_numbers_cli_and_postgres(session, tmp_path):
    from decimal import Decimal

    inputs = {
        "tiny.json": b'{"x":1e-400}',
        "large.json": b'{"x":9007199254740993.0}',
        "nested.json": b'{"values":[0.1,1e-400,9007199254740993.0,"1e-400",{"limit":1e400}]}',
    }
    entries = []
    for name, raw in inputs.items():
        (tmp_path / name).write_bytes(raw)
        entries.append({"file": name, "sha256": hashlib.sha256(raw).hexdigest()})
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(entries))
    code, report = await cli(manifest, *inputs)
    assert code == 0 and report["loaded"] == 3 and not report["incomplete"]
    docs = (await session.scalars(select(KBDocument).order_by(KBDocument.id))).all()
    assert len(docs) == 3
    for doc, (name, raw) in zip(docs, inputs.items(), strict=True):
        assert doc.filename.endswith(name)
        assert doc.content_hash == hashlib.sha256(raw).hexdigest()
        original = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
        saved = {
            s["heading"]: json.loads(s["text"], parse_float=Decimal, parse_int=Decimal)
            for s in doc.sections
        }
        assert original == saved
        if name != "nested.json":
            token = raw.decode().removeprefix('{"x":').removesuffix("}")
            assert doc.sections == [{"heading": "x", "level": 1, "text": token}]
            assert doc.text == "x\n" + token
        else:
            assert isinstance(saved["values"][1], Decimal)
            assert isinstance(saved["values"][3], str)
            assert doc.sections[0]["text"] == (
                '[0.1, 1e-400, 9007199254740993.0, "1e-400", {"limit": 1e400}]'
            )
            assert doc.text == "values\n" + doc.sections[0]["text"]
        print(
            "JSON_NUMBER_DB="
            + json.dumps(
                {"file": name, "text": doc.text, "sections": doc.sections}, ensure_ascii=False
            )
        )
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
