"""M5.2: настоящее чтение файлов и сохранение в отдельном PostgreSQL intake_test."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.models import KBChunk, KBDocument
from app.services.markdown_ingestion import ingest_markdown
from tests.conftest import _alembic_config

PACK = Path("data/course_pack")
KB_MANIFEST = PACK / "kb/manifest.json"
LEGACY_MANIFEST = PACK / "fixtures/legacy_formats_manifest.json"
HOURS = "Приём обращений ежедневно с 09:00 до 21:00, включая субботу и воскресенье."


async def load(session: AsyncSession, manifest: Path, *files: str) -> dict[str, Any]:
    # Чтение результатов в session не должно владеть транзакциями импортёра.
    async with AsyncSession(session.bind) as writer:
        return await ingest_markdown(writer, manifest, list(files))


def make_manifest(root: Path, **overrides: object) -> Path:
    raw = b"# FAQ\n\n## hours\nFrom the file.\n"
    (root / "faq-1.md").write_bytes(raw)
    metadata = {
        "file": "faq-1.md",
        "source_id": "faq",
        "version": "1",
        "content_hash": hashlib.sha256(raw).hexdigest(),
        "scope": "all",
        "status": "published",
        "sections": {"hours": "WRONG: this is not the file"},
        **overrides,
    }
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps([metadata]))
    return manifest


async def test_published_faq_metadata_and_repeat(session: AsyncSession) -> None:
    first = await load(session, KB_MANIFEST, "faq-1.md")
    second = await load(session, KB_MANIFEST, "faq-1.md")
    assert first["loaded"] == second["loaded"] == 1
    assert first["reports"][0]["document_id"] == second["reports"][0]["document_id"]
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 1
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.source_id == "faq" and doc.version == "1"
    assert doc.access_scope == "all" and doc.status == "published"
    assert doc.manifest_status == "published" and doc.ingestion_reason is None
    assert doc.valid_from == datetime(2026, 1, 1, tzinfo=UTC) and doc.valid_to is None
    assert doc.sections is not None
    assert next(s["text"] for s in doc.sections if s["heading"] == "hours") == HOURS
    assert doc.content_hash == hashlib.sha256((PACK / "kb/faq-1.md").read_bytes()).hexdigest()


async def test_text_comes_from_file_not_manifest(session: AsyncSession, tmp_path: Path) -> None:
    manifest = await asyncio.to_thread(make_manifest, tmp_path)
    await load(session, manifest, "faq-1.md")
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.sections is not None
    assert next(s["text"] for s in doc.sections if s["heading"] == "hours") == "From the file."
    assert doc.text is not None and "WRONG" not in doc.text


async def test_legacy_is_parsed_but_quarantined_without_invented_version(
    session: AsyncSession,
) -> None:
    first = await load(session, LEGACY_MANIFEST, "legacy_formats/faq.md")
    second = await load(session, LEGACY_MANIFEST, "legacy_formats/faq.md")
    assert first["loaded"] == 1 and not first["incomplete"]
    assert first["reports"][0]["admitted"] is False
    assert first["reports"][0]["document_id"] == second["reports"][0]["document_id"]
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 1
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.status == doc.manifest_status == "quarantine"
    assert doc.version is None and doc.valid_from is None and doc.valid_to is None
    assert doc.access_scope is None
    assert doc.source_id.endswith("legacy_formats_manifest.json#legacy_formats/faq.md")
    assert doc.text is not None
    assert "ежедневно 9:00–21:00" in doc.text
    assert "Наличные и карта после выполнения." in doc.text


async def test_missing_scope_revokes_publication_without_text_change(
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    manifest = await asyncio.to_thread(make_manifest, tmp_path)
    first = await load(session, manifest, "faq-1.md")
    metadata = json.loads(manifest.read_text())
    del metadata[0]["scope"]
    manifest.write_text(json.dumps(metadata))
    second = await load(session, manifest, "faq-1.md")
    assert first["reports"][0]["document_id"] == second["reports"][0]["document_id"]
    assert not second["reports"][0]["admitted"]
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.status == "quarantine" and doc.access_scope is None
    assert doc.manifest_status == "published" and doc.ingestion_reason == "missing_scope"


async def test_unlisted_document_has_no_implicit_access(
    session: AsyncSession, tmp_path: Path
) -> None:
    manifest = await asyncio.to_thread(make_manifest, tmp_path)
    unlisted = tmp_path / "unlisted-2026-v99.md"
    unlisted.write_text("# Unlisted\nUnknown metadata.\n")
    await load(session, manifest, unlisted.name)
    await load(session, manifest, unlisted.name)
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.status == "quarantine" and doc.access_scope is None
    assert doc.version is None and doc.valid_from is None
    assert doc.ingestion_reason is not None and "missing_metadata" in doc.ingestion_reason


@pytest.mark.parametrize("bad_first", [False, True])
async def test_mixed_batch_reports_missing_and_corrupt_file(
    session: AsyncSession,
    tmp_path: Path,
    bad_first: bool,
) -> None:
    manifest = await asyncio.to_thread(make_manifest, tmp_path)
    metadata = json.loads(manifest.read_text())
    broken = tmp_path / "broken.md"
    broken.write_bytes(b"\xff")
    metadata.append(
        {
            **metadata[0],
            "file": "broken.md",
            "source_id": "broken",
            "content_hash": hashlib.sha256(b"\xff").hexdigest(),
        }
    )
    manifest.write_text(json.dumps(metadata))
    files = ["faq-1.md", "missing.md", "broken.md"]
    if bad_first:
        files.reverse()
    result = await load(session, manifest, *files)
    assert (result["loaded"], result["failed"], result["incomplete"]) == (1, 2, True)
    errors = {r["file"]: r["reason"] for r in result["reports"] if r["outcome"] == "error"}
    assert errors == {"missing.md": "file_not_found", "broken.md": "invalid_utf8"}
    assert list((await session.scalars(select(KBDocument.source_id))).all()) == ["faq"]


async def test_hash_uses_exact_bytes_including_final_newline(
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    manifest = await asyncio.to_thread(make_manifest, tmp_path)
    source = tmp_path / "faq-1.md"
    source.write_bytes(source.read_bytes().rstrip(b"\n"))
    result = await load(session, manifest, source.name)
    assert result["reports"][0]["reason"] == "content_hash_mismatch"
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 0


async def test_equal_text_sources_keep_separate_access(
    session: AsyncSession, tmp_path: Path
) -> None:
    manifest = await asyncio.to_thread(make_manifest, tmp_path)
    metadata = json.loads(manifest.read_text())
    (tmp_path / "private.md").write_bytes((tmp_path / "faq-1.md").read_bytes())
    metadata.append(
        {**metadata[0], "file": "private.md", "source_id": "private", "scope": "client:7"}
    )
    manifest.write_text(json.dumps(metadata))
    await load(session, manifest, "faq-1.md", "private.md")
    docs = (await session.scalars(select(KBDocument))).all()
    assert len(docs) == 2 and docs[0].content_hash == docs[1].content_hash
    assert {d.source_id: d.access_scope for d in docs} == {"faq": "all", "private": "client:7"}


async def test_cli_partial_success_is_saved(session: AsyncSession, tmp_path: Path) -> None:
    manifest = await asyncio.to_thread(make_manifest, tmp_path)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.ingest",
        "--manifest",
        str(manifest),
        "--file",
        "missing.md",
        "--file",
        "faq-1.md",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 2, stderr.decode()
    result = json.loads(stdout)
    assert result["loaded"] == result["failed"] == 1
    assert result["reports"][0]["reason"] == "file_not_found"
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 1


def test_migration_preserves_existing_document(_schema: None) -> None:
    async def sql(statement: str) -> list[object]:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement))
                return list(result.scalars()) if result.returns_rows else []
        finally:
            await engine.dispose()

    cfg = _alembic_config()
    command.downgrade(cfg, "0002")
    try:
        asyncio.run(
            sql("""INSERT INTO kb_documents
            (source_id,version,content_hash,filename,access_scope,status)
            VALUES ('old','1','hash','old.md','all','published')""")
        )
        before = asyncio.run(sql("SELECT to_jsonb(d) FROM kb_documents d WHERE source_id='old'"))
        command.upgrade(cfg, "head")
        after = asyncio.run(
            sql("""SELECT to_jsonb(d) - ARRAY[
            'text','sections','manifest_source','manifest_status','ingestion_reason']
            FROM kb_documents d WHERE source_id='old'""")
        )
        assert before == after
        assert asyncio.run(sql("SELECT text IS NULL AND sections IS NULL FROM kb_documents")) == [
            True
        ]
    finally:
        command.upgrade(cfg, "head")
        asyncio.run(sql("DELETE FROM kb_documents WHERE source_id='old'"))


@pytest.mark.parametrize("initial_scope,target_scope", [("all", None), (None, "all")])
async def test_cli_missing_file_cannot_keep_or_expand_access(
    session: AsyncSession, tmp_path: Path, initial_scope: str | None, target_scope: str | None
) -> None:
    manifest = make_manifest(
        tmp_path, scope=initial_scope, status="published" if initial_scope else "quarantine"
    )
    first = await load(session, manifest, "faq-1.md")
    doc = (await session.scalars(select(KBDocument))).one()
    original_id, original_text, original_hash = doc.id, doc.text, doc.content_hash
    await session.rollback()
    metadata = json.loads(manifest.read_text())
    metadata[0].update(scope=target_scope, status="published" if target_scope else "quarantine")
    manifest.write_text(json.dumps(metadata))
    (tmp_path / "faq-1.md").unlink()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.ingest",
        "--manifest",
        str(manifest),
        "--file",
        "faq-1.md",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    report = json.loads(stdout)
    assert process.returncode == 2, stderr.decode()
    assert report["reports"][0]["reason"] == "file_not_found"
    session.expire_all()
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.id == original_id == first["reports"][0]["document_id"]
    assert doc.text == original_text and doc.content_hash == original_hash
    print("access after missing file:", doc.id, doc.status, doc.access_scope)
    assert doc.status == "quarantine" and doc.access_scope is None


def test_unknown_version_migration_preserves_documents_and_links(
    _schema: None, tmp_path: Path
) -> None:
    async def sql(statement: str) -> list[dict[str, Any]]:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement))
                return [dict(row) for row in result.mappings()] if result.returns_rows else []
        finally:
            await engine.dispose()

    manifest = make_manifest(tmp_path, source_id="legacy", version=None)
    filename = str(tmp_path / "faq-1.md")
    cfg = _alembic_config()
    command.downgrade(cfg, "0002")
    try:
        # Parameter binding for paths; old schema allows both NULL versions.
        async def seed() -> None:
            engine = create_async_engine(get_settings().database_url)
            try:
                async with engine.begin() as conn:
                    await conn.execute(
                        text("""
                        INSERT INTO kb_documents
                        (id,source_id,version,content_hash,filename,status)
                        VALUES (101,'legacy',NULL,'old-a',:filename,'quarantine'),
                               (102,'legacy',NULL,'old-b','neighbor.md','quarantine')
                    """),
                        {"filename": filename},
                    )
                    await conn.execute(
                        text("""
                        INSERT INTO kb_chunks(id,doc_id,chunk_index,text)
                        VALUES (201,101,0,'first'),(202,102,0,'second')
                    """)
                    )
            finally:
                await engine.dispose()

        asyncio.run(seed())
        before = asyncio.run(
            sql("SELECT id,source_id,version,filename,content_hash FROM kb_documents ORDER BY id")
        )
        links = asyncio.run(sql("SELECT id,doc_id,text FROM kb_chunks ORDER BY id"))
        command.upgrade(cfg, "head")
        after = asyncio.run(
            sql("SELECT id,source_id,version,filename,content_hash FROM kb_documents ORDER BY id")
        )
        assert before == after
        assert asyncio.run(sql("SELECT id,doc_id,text FROM kb_chunks ORDER BY id")) == links
        print("migration documents before/after:", before, after, "links:", links)

        async def reload() -> dict[str, Any]:
            engine = create_async_engine(get_settings().database_url)
            try:
                async with AsyncSession(engine) as writer:
                    return await ingest_markdown(writer, manifest, ["faq-1.md"])
            finally:
                await engine.dispose()

        report = asyncio.run(reload())
        assert report["reports"][0]["document_id"] == 101
        assert asyncio.run(reload())["reports"][0]["document_id"] == 101
        docs = asyncio.run(sql("SELECT id,content_hash,text FROM kb_documents ORDER BY id"))
        assert len(docs) == 2 and docs[0]["text"] == "FAQ\n\nhours\nFrom the file."
        assert docs[1] == {"id": 102, "content_hash": "old-b", "text": None}
        assert asyncio.run(sql("SELECT id,doc_id,text FROM kb_chunks ORDER BY id")) == links

        # Even a pre-existing duplicate of the full unknown-version identity is preserved.
        asyncio.run(
            sql("""
            INSERT INTO kb_documents(source_id,version,filename,content_hash,status)
            SELECT source_id,version,filename,'duplicate','quarantine'
            FROM kb_documents WHERE id=101
        """)
        )
        snapshot = asyncio.run(sql("SELECT to_jsonb(d) AS row FROM kb_documents d ORDER BY id"))
        report = asyncio.run(reload())
        assert report["reports"][0]["reason"] == "ambiguous_document_identity"
        assert (
            asyncio.run(sql("SELECT to_jsonb(d) AS row FROM kb_documents d ORDER BY id"))
            == snapshot
        )
    finally:
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")


@pytest.mark.parametrize(
    "initial_scope,target_scope,expected_scope",
    [
        ("all", "client:9", "client:9"),
        ("client:7", "all", "client:7"),
        ("client:7", "client:9", "client:7"),
    ],
)
async def test_failed_hash_only_restricts_existing_scope(
    session: AsyncSession,
    tmp_path: Path,
    initial_scope: str,
    target_scope: str,
    expected_scope: str,
) -> None:
    manifest = make_manifest(tmp_path, scope=initial_scope)
    await load(session, manifest, "faq-1.md")
    metadata = json.loads(manifest.read_text())
    metadata[0]["scope"] = target_scope
    manifest.write_text(json.dumps(metadata))
    (tmp_path / "faq-1.md").write_text("Changed and unverified")
    report = await load(session, manifest, "faq-1.md")
    assert report["reports"][0]["reason"] == "content_hash_mismatch"
    doc = (await session.scalars(select(KBDocument))).one()
    assert doc.access_scope == expected_scope
    assert doc.status == "published" and doc.text == "FAQ\n\nhours\nFrom the file."


async def test_missing_file_does_not_create_published_document(
    session: AsyncSession, tmp_path: Path
) -> None:
    manifest = make_manifest(tmp_path)
    (tmp_path / "faq-1.md").unlink()
    report = await load(session, manifest, "faq-1.md")
    assert report["reports"][0]["reason"] == "file_not_found"
    assert report["reports"][0]["access_restricted"] is False
    assert await session.scalar(select(func.count()).select_from(KBDocument)) == 0
