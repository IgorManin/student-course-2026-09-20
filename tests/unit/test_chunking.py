"""M5.3 with the real, revision-pinned model tokenizer (cached after first run)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tokenizers import Tokenizer

from app.services.chunking import (
    ChunkingConfig,
    ChunkingError,
    ChunkMetadata,
    Section,
    chunk_document,
    get_tokenizer,
    token_count,
)

WARRANTY = "Гарантия — 12 месяцев с даты акта. Повреждения по вине клиента исключены"
PRICE = "Мытьё — 500 ₽/м², минимум 2 м²"


def metadata(**overrides: object) -> ChunkMetadata:
    return ChunkMetadata.model_validate(
        {
            "source_id": "example",
            "doc_id": 1,
            "version": "1",
            "filename": "example.md",
            "access_scope": "all",
            "status": "published",
            "section": "Условия",
            **overrides,
        }
    )


def boundary_example(condition: str) -> str:
    # The unstructured 96-token window would cut INSIDE the condition. All filler
    # paragraphs are distinct, so a dropped paragraph cannot hide behind overlap.
    config = ChunkingConfig(size=96, overlap=16)
    prefix: list[str] = []
    first_clause = condition.split(". ")[0] if condition == WARRANTY else "Мытьё — 500 ₽"
    while token_count("\n\n".join([*prefix, first_clause]), config) <= config.size:
        prefix.append(f"Справочная информация {len(prefix)}.")
    prefix.pop()
    assert token_count("\n\n".join([*prefix, first_clause]), config) <= config.size
    assert token_count("\n\n".join([*prefix, condition]), config) > config.size
    return "\n\n".join([*prefix, condition, "Конец документа."])


@pytest.mark.parametrize("condition", [WARRANTY, PRICE])
@pytest.mark.parametrize("size", [96, 64])
def test_boundary_preserves_conditions_and_all_paragraphs(condition: str, size: int) -> None:
    config = ChunkingConfig(size=size, overlap=16)
    content = boundary_example(condition)
    chunks = chunk_document(content, metadata(), config=config)
    assert chunks == chunk_document(content, metadata(), config=config)
    assert len(chunks) > 1
    assert len({c.id for c in chunks}) == len(chunks)
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    tokenizer = Tokenizer.from_pretrained(config.model_id, revision=config.revision)
    tokenizer.no_truncation()
    tokenizer.no_padding()
    lengths = [len(tokenizer.encode(c.text, add_special_tokens=True).ids) for c in chunks]
    assert all(n == c.token_count <= size <= 128 for n, c in zip(lengths, chunks, strict=True))
    assert all(0 <= c.overlap_tokens <= 16 for c in chunks)
    for paragraph in content.split("\n\n"):
        assert any(paragraph in c.text for c in chunks)
    containing = [c for c in chunks if condition in c.text]
    assert containing
    # No isolated guarantee/price without its qualifier in ANY emitted chunk.
    for chunk in chunks:
        if "12 месяцев" in chunk.text or "500 ₽" in chunk.text:
            assert condition in chunk.text
    print(
        {
            "size": size,
            "overlap": 16,
            "chunks": len(chunks),
            "token_counts": lengths,
            "actual_overlap": [c.overlap_tokens for c in chunks],
            "condition_chunk": containing[0].text,
        }
    )


@pytest.mark.parametrize("condition", [WARRANTY, PRICE])
def test_short_example_is_one_chunk(condition: str) -> None:
    assert [c.text for c in chunk_document(condition, metadata())] == [condition]


def test_exception_in_separate_paragraph_is_grouped() -> None:
    content = boundary_example(WARRANTY).replace("акта. Повреждения", "акта.\n\nПовреждения")
    chunks = chunk_document(content, metadata())
    for chunk in chunks:
        if "12 месяцев" in chunk.text:
            assert "Повреждения по вине клиента исключены" in chunk.text


def test_model_tokens_special_tokens_and_no_truncation() -> None:
    config = ChunkingConfig()
    tokenizer = get_tokenizer(config.model_id, config.revision)
    assert tokenizer.num_special_tokens_to_add(False) == 2
    assert token_count(PRICE, config) == token_count(PRICE, config, special=False) + 2
    assert token_count("слово " * 300, config) > 128
    assert token_count(PRICE, config, special=False) != len(PRICE.split())


@pytest.mark.parametrize("text", ["строка " * 300, "| " + "поле | " * 300])
def test_oversized_atomic_block_is_explicit_error(text: str) -> None:
    with pytest.raises(ChunkingError, match="atomic_block_exceeds_window"):
        chunk_document("Короткое вступление.\n\n" + text, metadata())


def test_headings_metadata_and_quarantine_are_preserved() -> None:
    sections = (
        Section(heading="FAQ", level=1, text=""),
        Section(heading="hours", level=2, text="Каждый день.", page=2),
        Section(heading="hours", level=2, text="Другой раздел.", page=3),
    )
    m = metadata(sections=sections, version=None, access_scope=None, status="quarantine")
    chunks = chunk_document("FAQ\n\nhours\nКаждый день.\n\nhours\nДругой раздел.", m)
    refs = [r for c in chunks for r in c.section_refs]
    assert [r.section_index for r in refs] == [1, 2]
    assert [r.page for r in refs] == [2, 3]
    assert len(chunks) == 1
    assert chunks[0].text[refs[1].start_char : refs[1].end_char] == "FAQ\nhours\n\nДругой раздел."
    assert all(c.section == "FAQ / hours" for c in chunks)
    assert all(c.text.startswith("FAQ\nhours\n\n") for c in chunks)
    assert all(
        c.version is None and c.access_scope is None and c.status == "quarantine" for c in chunks
    )
    assert all(c.source_id == "example" and c.doc_id == 1 for c in chunks)
    with pytest.raises(ChunkingError, match="sections_text_mismatch"):
        chunk_document("Unrelated manifest text", m)


def test_config_and_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHUNK_SIZE", "64")
    assert ChunkingConfig().size == 64
    for kwargs in ({"size": 129}, {"size": 16, "overlap": 16}, {"overlap": -1}):
        with pytest.raises(ValidationError):
            ChunkingConfig(**kwargs)
    first = chunk_document(PRICE, metadata())[0]
    assert first.id != chunk_document(PRICE, metadata(source_id="other"))[0].id
    assert first.id != chunk_document(PRICE, metadata(access_scope="client:7"))[0].id
    assert first.id != chunk_document(PRICE, metadata(), config=ChunkingConfig(size=96))[0].id


def test_neighbor_sections_pack_without_special_names_and_respect_budget() -> None:
    sections = (
        Section(heading="Альфа", level=1, text="Первое утверждение.", page=4),
        Section(heading="Бета", level=1, text="Второе утверждение.", page=5),
    )
    content = "Альфа\nПервое утверждение.\n\nБета\nВторое утверждение."
    m = metadata(sections=sections, source_id="arbitrary", doc_id=17)
    merged = chunk_document(content, m, config=ChunkingConfig(size=64, overlap=16))
    assert len(merged) == 1
    assert [r.section for r in merged[0].section_refs] == ["Альфа", "Бета"]
    assert [r.page for r in merged[0].section_refs] == [4, 5]
    for section, ref in zip(sections, merged[0].section_refs, strict=True):
        assert (
            merged[0].text[ref.start_char : ref.end_char] == section.heading + "\n\n" + section.text
        )
    tokenizer = get_tokenizer(ChunkingConfig().model_id, ChunkingConfig().revision)
    single_lengths = [len(tokenizer.encode(s.heading + "\n\n" + s.text).ids) for s in sections]
    size = max(single_lengths)
    separate = chunk_document(content, m, config=ChunkingConfig(size=size, overlap=0))
    assert len(separate) == 2
    assert [c.chunk_index for c in separate] == [0, 1]
    assert all(len(tokenizer.encode(c.text).ids) == c.token_count <= size for c in separate)
    assert separate == chunk_document(content, m, config=ChunkingConfig(size=size, overlap=0))
