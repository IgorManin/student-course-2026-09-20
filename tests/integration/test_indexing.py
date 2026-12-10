"""M5.4: inspect actual PostgreSQL rows; only intake_test fixtures may mutate DB."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models import KBDocument
from app.services.chunking import ChunkingConfig
from app.services.embeddings import embed_query, get_embedder
from app.services.indexing import (
    IndexingError,
    IndexMetadata,
    available_chunks,
    delete_source,
    reindex_document,
)
from app.services.markdown_ingestion import ingest_markdown
from tests.conftest import _alembic_config

NOW = datetime(2026, 12, 10, tzinfo=UTC)
MANIFEST = Path("data/course_pack/kb/manifest.json")


class FakeEmbedder:
    def __init__(self, fingerprint: str = "a" * 64, fail_at: int | None = None):
        self.fingerprint = fingerprint
        self.calls = 0
        self.fail_at = fail_at

    def encode(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.calls == self.fail_at:
            raise RuntimeError("controlled_embedding_failure")
        return [[1.0] + [0.0] * 383 for _ in texts]


def factory(session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(session.bind, expire_on_commit=False)


async def load(session: AsyncSession, manifest: Path, *files: str) -> list[int]:
    async with factory(session)() as writer:
        result = await ingest_markdown(writer, manifest, list(files))
    assert result["failed"] == 0, result
    return [r["document_id"] for r in result["reports"]]


async def index(session: AsyncSession, doc_id: int, embedder: Any, **kwargs: Any) -> dict[str, Any]:
    async with factory(session)() as reader:
        doc = await reader.get(KBDocument, doc_id)
        assert doc is not None
        args = (doc.source_id, doc.version, doc.content_hash, IndexMetadata.from_document(doc))
    return await reindex_document(*args, sessions=factory(session), embedder=embedder, **kwargs)


async def rows(
    session: AsyncSession, statement: str, params: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    async with factory(session)() as reader:
        return [dict(r) for r in (await reader.execute(text(statement), params)).mappings()]


async def accessible(
    session: AsyncSession, fp: str, as_of: datetime = NOW, scope: str | None = None
) -> list[str]:
    async with factory(session)() as reader:
        return [
            c.text
            for c in await reader.scalars(
                available_chunks(as_of=as_of, scope=scope, embedding_fingerprint=fp)
            )
        ]


async def test_arrival_period_repeat_and_model_change(session: AsyncSession) -> None:
    ids = await load(session, MANIFEST, "arrival-1.md", "arrival-2.md")
    embedder = FakeEmbedder()
    for doc_id in ids:
        await index(session, doc_id, embedder)
    before = await rows(session, "SELECT id,chunk_uid,text FROM kb_chunks ORDER BY id")
    assert len(before) == 2
    for doc_id in ids:
        assert (await index(session, doc_id, embedder))["outcome"] == "unchanged"
    assert embedder.calls == 2
    assert before == await rows(session, "SELECT id,chunk_uid,text FROM kb_chunks ORDER BY id")
    active = await accessible(session, embedder.fingerprint)
    assert any("24 часов" in t or "24 часа" in t for t in active)
    assert all("48 часов" not in t for t in active)
    historical = await accessible(session, embedder.fingerprint, datetime(2026, 5, 31, tzinfo=UTC))
    assert any("48 часов" in t for t in historical)
    boundary = await accessible(session, embedder.fingerprint, datetime(2026, 6, 1, tzinfo=UTC))
    assert all("48 часов" not in t for t in boundary)
    changed = FakeEmbedder("b" * 64)
    assert await accessible(session, changed.fingerprint) == []
    await index(session, ids[1], changed)
    assert changed.calls == 1
    assert await accessible(session, embedder.fingerprint) == []
    assert await accessible(session, changed.fingerprint)


def manifest_at(root: Path) -> Path:
    raw = Path("data/course_pack/kb/faq-1.md").read_bytes()
    (root / "first.md").write_bytes(raw)
    (root / "second.md").write_bytes(raw)
    entries = [
        {
            "file": f"{name}.md",
            "source_id": name,
            "version": "1",
            "scope": scope,
            "status": "published",
            "valid_from": "2026-01-01T00:00:00Z",
            "content_hash": hashlib.sha256(raw).hexdigest(),
        }
        for name, scope in [("first", "all"), ("second", "client:7")]
    ]
    path = root / "manifest.json"
    path.write_text(json.dumps(entries))
    return path


async def test_equal_hash_acl_revocation_and_delete(session: AsyncSession, tmp_path: Path) -> None:
    manifest = manifest_at(tmp_path)
    ids = await load(session, manifest, "first.md", "second.md")
    embedder = FakeEmbedder()
    for doc_id in ids:
        await index(session, doc_id, embedder)
    neighbor = await rows(
        session,
        "SELECT to_jsonb(c) AS row FROM kb_chunks c JOIN "
        "kb_documents d ON c.doc_id=d.id WHERE d.source_id='second'",
    )
    assert len(await accessible(session, embedder.fingerprint)) == 2
    assert len(await accessible(session, embedder.fingerprint, scope="client:7")) == 4
    entries = json.loads(manifest.read_text())
    entries[0]["scope"] = "client:9"
    manifest.write_text(json.dumps(entries))
    await load(session, manifest, "first.md")
    assert await accessible(session, embedder.fingerprint) == []
    assert len(await accessible(session, embedder.fingerprint, scope="client:9")) == 2
    await index(session, ids[0], embedder)
    assert embedder.calls == 4  # Metadata-only rebuild reuses this document's vectors.
    entries[0].update(scope=None, status="quarantine")
    manifest.write_text(json.dumps(entries))
    (tmp_path / "first.md").unlink()
    async with factory(session)() as writer:
        report = await ingest_markdown(writer, manifest, ["first.md"])
    assert report["reports"][0]["reason"] == "file_not_found"
    acl = await rows(
        session,
        "SELECT c.status,c.access_scope FROM kb_chunks c JOIN "
        "kb_documents d ON d.id=c.doc_id WHERE d.source_id='first'",
    )
    assert acl == [{"status": "quarantine", "access_scope": None}] * 2
    assert await accessible(session, embedder.fingerprint, scope="client:9") == []
    assert neighbor == await rows(
        session,
        "SELECT to_jsonb(c) AS row FROM kb_chunks c JOIN "
        "kb_documents d ON c.doc_id=d.id WHERE d.source_id='second'",
    )
    await delete_source("first", sessions=factory(session))
    assert neighbor == await rows(session, "SELECT to_jsonb(c) AS row FROM kb_chunks c")
    assert len(await accessible(session, embedder.fingerprint, scope="client:7")) == 2


async def test_failure_does_not_publish_partial_or_restore_revoked(
    session: AsyncSession, tmp_path: Path
) -> None:
    manifest = manifest_at(tmp_path)
    ids = await load(session, manifest, "first.md")
    cfg = ChunkingConfig(size=32, overlap=8)
    old = FakeEmbedder()
    await index(session, ids[0], old, config=cfg)
    before = await rows(session, "SELECT to_jsonb(c) AS row FROM kb_chunks c ORDER BY id")
    assert len(before) > 1
    failing = FakeEmbedder("c" * 64, fail_at=2)
    with pytest.raises(RuntimeError, match="controlled_embedding_failure"):
        await index(session, ids[0], failing, config=cfg)
    assert failing.calls == 2
    assert before == await rows(session, "SELECT to_jsonb(c) AS row FROM kb_chunks c ORDER BY id")
    assert await accessible(session, failing.fingerprint) == []
    entries = json.loads(manifest.read_text())
    entries[0].update(scope=None, status="quarantine")
    manifest.write_text(json.dumps(entries))
    await load(session, manifest, "first.md")
    revoked = await rows(session, "SELECT to_jsonb(c) AS row FROM kb_chunks c ORDER BY id")
    with pytest.raises(RuntimeError):
        await index(session, ids[0], FakeEmbedder("d" * 64, fail_at=2), config=cfg)
    assert revoked == await rows(session, "SELECT to_jsonb(c) AS row FROM kb_chunks c ORDER BY id")
    assert await accessible(session, old.fingerprint) == []


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("RUN_EMBEDDING_LIVE") != "1", reason="Requires cached real model weights"
)
async def test_real_model_end_to_end(session: AsyncSession, tmp_path: Path) -> None:
    embedder = await asyncio.to_thread(get_embedder)
    ids = await load(session, MANIFEST, "arrival-1.md", "arrival-2.md", "warranty-1.md")
    for doc_id in ids:
        await index(session, doc_id, embedder)
    facts = await rows(
        session,
        "SELECT vector_dims(embedding) AS dim, "
        "vector_norm(embedding) AS norm, section_refs, "
        "search_vector IS NOT NULL AS fts FROM kb_chunks ORDER BY "
        "id",
    )
    assert len(facts) == 3 and all(
        r["dim"] == 384 and abs(r["norm"] - 1) < 0.001 and r["fts"] for r in facts
    )
    assert len(facts[-1]["section_refs"]) == 3
    assert all("48 часов" not in t for t in await accessible(session, embedder.fingerprint))
    assert (await index(session, ids[1], embedder))["outcome"] == "unchanged"
    query_vector = await asyncio.to_thread(embed_query, "Когда приедет мастер?")
    assert len(query_vector) == 384
    manifest = manifest_at(tmp_path)
    twins = await load(session, manifest, "first.md", "second.md")
    for doc_id in twins:
        await index(session, doc_id, embedder)
    before = await rows(session, "SELECT id,chunk_uid FROM kb_chunks ORDER BY id")
    for doc_id in twins:
        assert (await index(session, doc_id, embedder))["outcome"] == "unchanged"
    assert before == await rows(session, "SELECT id,chunk_uid FROM kb_chunks ORDER BY id")
    entries = json.loads(manifest.read_text())
    entries[0].update(scope=None, status="quarantine")
    manifest.write_text(json.dumps(entries))
    await load(session, manifest, "first.md")
    active = await accessible(session, embedder.fingerprint)
    assert len(active) == 2  # Current arrival + warranty, no revoked/public FAQ.
    await delete_source("second", sessions=factory(session))
    assert len(await accessible(session, embedder.fingerprint, scope="client:7")) == 2
    print("REAL_INDEX", facts, "MODEL", embedder.fingerprint)


def test_migration_preserves_existing_chunks(_schema: None) -> None:
    async def sql(statement: str) -> list[dict[str, Any]]:
        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement))
                return [dict(r) for r in result.mappings()] if result.returns_rows else []
        finally:
            await engine.dispose()

    cfg = _alembic_config()
    command.downgrade(cfg, "0003")
    try:
        asyncio.run(
            sql(
                "INSERT INTO "
                "kb_documents(id,source_id,version,filename,content_hash) "
                "VALUES(9000000,'legacy','1','legacy.md','old')"
            )
        )
        asyncio.run(
            sql(
                "INSERT INTO kb_chunks(id,doc_id,chunk_index,text,section) "
                "VALUES(9000000,9000000,0,'legacy text','old section')"
            )
        )
        before = asyncio.run(sql("SELECT id,doc_id,text,section FROM kb_chunks"))
        command.upgrade(cfg, "head")
        assert before == asyncio.run(sql("SELECT id,doc_id,text,section FROM kb_chunks"))
        assert asyncio.run(sql("SELECT embedding IS NULL AS unindexed FROM kb_chunks")) == [
            {"unindexed": True}
        ]
        indexes = asyncio.run(sql("SELECT indexname FROM pg_indexes WHERE tablename='kb_chunks'"))
        assert {"ix_kb_chunks_embedding_hnsw", "ix_kb_chunks_search_gin"} <= {
            r["indexname"] for r in indexes
        }
        print("MIGRATION", before, indexes)
    finally:
        command.upgrade(cfg, "head")
        asyncio.run(sql("DELETE FROM kb_documents WHERE id=9000000"))


async def test_content_update_failure_hides_old_hash_without_touching_neighbor(
    session: AsyncSession, tmp_path: Path
) -> None:
    manifest = manifest_at(tmp_path)
    ids = await load(session, manifest, "first.md", "second.md")
    cfg = ChunkingConfig(size=32, overlap=8)
    embedder = FakeEmbedder()
    for doc_id in ids:
        await index(session, doc_id, embedder, config=cfg)
    before = await rows(session, "SELECT to_jsonb(c) AS row FROM kb_chunks c ORDER BY id")
    raw = await asyncio.to_thread((tmp_path / "first.md").read_bytes)
    raw = raw.replace(b"09:00", b"10:00").replace(b"21:00", b"22:00")
    (tmp_path / "first.md").write_bytes(raw)
    entries = json.loads(manifest.read_text())
    entries[0]["content_hash"] = hashlib.sha256(raw).hexdigest()
    manifest.write_text(json.dumps(entries))
    await load(session, manifest, "first.md")
    with pytest.raises(RuntimeError):
        await index(session, ids[0], FakeEmbedder("e" * 64, fail_at=2), config=cfg)
    assert before == await rows(session, "SELECT to_jsonb(c) AS row FROM kb_chunks c ORDER BY id")
    assert await accessible(session, embedder.fingerprint) == []
    neighbor = await rows(
        session,
        "SELECT to_jsonb(c) AS row FROM kb_chunks c JOIN "
        "kb_documents d ON c.doc_id=d.id WHERE d.source_id='second' "
        "ORDER BY c.id",
    )
    await index(session, ids[0], embedder, config=cfg)
    assert any("10:00" in t for t in await accessible(session, embedder.fingerprint))
    assert all("09:00" not in t for t in await accessible(session, embedder.fingerprint))
    assert neighbor == await rows(
        session,
        "SELECT to_jsonb(c) AS row FROM kb_chunks c JOIN "
        "kb_documents d ON c.doc_id=d.id WHERE d.source_id='second' "
        "ORDER BY c.id",
    )


async def test_database_failure_rolls_back_delete_and_partial_insert(session: AsyncSession) -> None:
    ids = await load(session, MANIFEST, "faq-1.md")
    await index(session, ids[0], FakeEmbedder())
    before = await rows(session, "SELECT to_jsonb(c) AS row FROM kb_chunks c ORDER BY id")
    async with factory(session)() as writer, writer.begin():
        await writer.execute(
            text("""CREATE FUNCTION test_fail_chunk() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.chunk_index=1 THEN RAISE EXCEPTION 'controlled_insert_failure'; END IF;
            RETURN NEW; END $$""")
        )
        await writer.execute(
            text(
                "CREATE TRIGGER test_fail_chunk BEFORE INSERT ON kb_chunks "
                "FOR EACH ROW EXECUTE FUNCTION test_fail_chunk()"
            )
        )
    try:
        with pytest.raises(SQLAlchemyError):
            await index(
                session, ids[0], FakeEmbedder("f" * 64), config=ChunkingConfig(size=32, overlap=8)
            )
        assert before == await rows(
            session, "SELECT to_jsonb(c) AS row FROM kb_chunks c ORDER BY id"
        )
    finally:
        async with factory(session)() as writer, writer.begin():
            await writer.execute(text("DROP TRIGGER test_fail_chunk ON kb_chunks"))
            await writer.execute(text("DROP FUNCTION test_fail_chunk()"))


async def test_concurrent_revocation_prevents_stale_publication(session: AsyncSession) -> None:
    from app.services.indexing import IndexingError

    ids = await load(session, MANIFEST, "faq-1.md")
    old = FakeEmbedder()
    await index(session, ids[0], old)

    class RevokingEmbedder(FakeEmbedder):
        def encode(self, texts: list[str]) -> list[list[float]]:
            async def revoke() -> None:
                engine = create_async_engine(get_settings().database_url)
                try:
                    async with engine.begin() as conn:
                        await conn.execute(
                            text(
                                "UPDATE kb_documents SET "
                                "status='quarantine',access_scope=NULL WHERE id=:id"
                            ),
                            {"id": ids[0]},
                        )
                finally:
                    await engine.dispose()

            if self.calls == 0:
                asyncio.run(revoke())
            return super().encode(texts)

    with pytest.raises(IndexingError, match="document_changed_during_build"):
        await index(session, ids[0], RevokingEmbedder("9" * 64))
    assert await accessible(session, old.fingerprint) == []
    assert all(
        r["status"] == "quarantine" and r["access_scope"] is None
        for r in await rows(session, "SELECT status,access_scope FROM kb_chunks")
    )


class PausedEmbedder(FakeEmbedder):
    """The first embedding explicitly hands control to the competing transaction."""

    def __init__(self) -> None:
        super().__init__("f" * 64)
        self.started = Event()
        self.resume = Event()

    def encode(self, texts: list[str]) -> list[list[float]]:
        if self.calls == 0:
            self.started.set()
            if not self.resume.wait(timeout=30):
                raise RuntimeError("test_synchronization_timeout")
        return super().encode(texts)


@pytest.mark.parametrize("initially_indexed", [False, True])
async def test_publication_generation_race(session: AsyncSession, initially_indexed: bool) -> None:
    [doc_id] = await load(session, MANIFEST, "faq-1.md")
    if initially_indexed:
        await index(session, doc_id, FakeEmbedder())
    # Separate sessions; neither shares an identity map or transaction with the other.
    async with factory(session)() as session_a, factory(session)() as session_b:
        paused = PausedEmbedder()
        build_a = asyncio.create_task(index(session_a, doc_id, paused))
        stale = None
        try:
            assert await asyncio.to_thread(paused.started.wait, 30)
            model_b = FakeEmbedder("0" * 64)  # Publication order is not fingerprint order.
            assert (await index(session_b, doc_id, model_b))["outcome"] == "indexed"
            published_b = await rows(session_b, "SELECT * FROM kb_chunks ORDER BY id")
            assert len(published_b) == 2
            assert all(r["embedding_fingerprint"] == model_b.fingerprint for r in published_b)
        finally:
            paused.resume.set()
            try:
                await build_a
            except IndexingError as exc:
                stale = str(exc)
        after = await rows(session_b, "SELECT * FROM kb_chunks ORDER BY id")
        assert after == published_b, "A replaced the physical rows published by B"
        assert stale == "index_changed_during_build"
        async with factory(session_b)() as reader:
            visible = list(
                await reader.scalars(
                    available_chunks(
                        as_of=NOW, scope=None, embedding_fingerprint=model_b.fingerprint
                    )
                )
            )
        assert sorted(c.id for c in visible) == [r["id"] for r in published_b]
        assert all(c.embedding_fingerprint == model_b.fingerprint for c in visible)
        assert (await index(session_b, doc_id, model_b))["outcome"] == "unchanged"
        assert await rows(session_b, "SELECT * FROM kb_chunks ORDER BY id") == published_b
        # A new sequential build may intentionally switch back to another model.
        assert (await index(session_a, doc_id, FakeEmbedder("f" * 64)))["outcome"] == "indexed"


async def test_deleted_document_cannot_be_republished(
    session: AsyncSession, tmp_path: Path
) -> None:
    ids = await load(session, manifest_at(tmp_path), "first.md", "second.md")
    for doc_id in ids:
        await index(session, doc_id, FakeEmbedder())
    neighbor_sql = "SELECT * FROM kb_chunks WHERE doc_id=:doc_id ORDER BY id"
    neighbor_params = {"doc_id": ids[1]}
    neighbor = await rows(session, neighbor_sql, neighbor_params)
    paused = PausedEmbedder()
    build = asyncio.create_task(index(session, ids[0], paused))
    try:
        assert await asyncio.to_thread(paused.started.wait, 30)
        await delete_source("first", sessions=factory(session))
    finally:
        paused.resume.set()
        with pytest.raises(IndexingError, match="document_changed_during_build"):
            await build
    assert (
        await rows(session, "SELECT id FROM kb_documents WHERE id=:doc_id", {"doc_id": ids[0]})
        == []
    )
    assert (
        await rows(session, "SELECT id FROM kb_chunks WHERE doc_id=:doc_id", {"doc_id": ids[0]})
        == []
    )
    assert await rows(session, neighbor_sql, neighbor_params) == neighbor
    assert await accessible(session, paused.fingerprint) == []
