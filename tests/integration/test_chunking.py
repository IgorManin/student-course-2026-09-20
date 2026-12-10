"""M5.2 PostgreSQL record -> M5.3 DTO; no chunk/index writes."""

from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tokenizers import Tokenizer

from app.models import KBChunk, KBDocument
from app.services.chunking import ChunkingConfig, chunk_document, metadata_from_document
from app.services.markdown_ingestion import ingest_markdown


async def test_chunk_real_faq_from_verified_database_record(session: AsyncSession) -> None:
    report = await ingest_markdown(session, Path("data/course_pack/kb/manifest.json"), ["faq-1.md"])
    assert report["loaded"] == 1
    document = (await session.scalars(select(KBDocument))).one()
    assert document.text is not None
    chunks = chunk_document(document.text, metadata_from_document(document))
    hours = next(
        c for c in chunks if any(r.section and r.section.endswith("hours") for r in c.section_refs)
    )
    assert (
        "Приём обращений ежедневно с 09:00 до 21:00, включая субботу и воскресенье." in hours.text
    )
    assert hours.doc_id == document.id and hours.source_id == "faq" and hours.version == "1"
    assert hours.access_scope == "all" and hours.status == "published"
    assert chunks == chunk_document(document.text, metadata_from_document(document))
    assert await session.scalar(select(func.count()).select_from(KBChunk)) == 0
    print(hours.model_dump_json())


async def test_real_warranty_keeps_term_with_exception(session: AsyncSession) -> None:
    report = await ingest_markdown(
        session, Path("data/course_pack/kb/manifest.json"), ["warranty-1.md"]
    )
    assert report["loaded"] == 1
    document = (await session.scalars(select(KBDocument))).one()
    assert document.text is not None
    for size in (96, 64):
        config = ChunkingConfig(size=size, overlap=16)
        chunks = chunk_document(document.text, metadata_from_document(document), config=config)
        together = [
            c
            for c in chunks
            if "12 месяцев с даты акта" in c.text
            and "Повреждения по вине заказчика не покрываются гарантией." in c.text
        ]
        assert together, [c.text for c in chunks]
        tokenizer = Tokenizer.from_pretrained(config.model_id, revision=config.revision)
        tokenizer.no_truncation()
        tokenizer.no_padding()
        combined = together[0]
        assert (
            len(tokenizer.encode(combined.text, add_special_tokens=True).ids)
            == combined.token_count
            <= size
        )
        refs = {r.section_index: r for r in combined.section_refs}
        assert refs[1].section == "Гарантийные условия / term"
        assert refs[2].section == "Гарантийные условия / exception"
        term = combined.text[refs[1].start_char : refs[1].end_char]
        exception = combined.text[refs[2].start_char : refs[2].end_char]
        assert "12 месяцев с даты акта" in term and "term" in term
        assert "Повреждения по вине заказчика" in exception and "exception" in exception
        assert chunks == chunk_document(
            document.text, metadata_from_document(document), config=config
        )
        print(size, together[0].model_dump_json())
