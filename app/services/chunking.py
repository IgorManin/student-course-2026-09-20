"""M5.3: deterministic paragraph chunks; no embeddings or database writes."""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from tokenizers import Tokenizer

from app.models.knowledge import KBDocument
from app.services.markdown_ingestion import extract_markdown


class ChunkingError(ValueError):
    """Explicit failure: no partial list or silently truncated text."""


class ChunkingConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CHUNK_", frozen=True)

    size: int = Field(default=96, gt=0)
    overlap: int = Field(default=16, ge=0)
    # The course fixes both the tokenizer revision and SentenceTransformer's window.
    model_id: Literal["sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"] = (
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    )
    revision: Literal["e8f8c211226b894fcb81acc59f3b34ba3efd5f42"] = (
        "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
    )
    model_max_tokens: int = Field(default=128, gt=0, le=128)

    @model_validator(mode="after")
    def valid_window(self) -> ChunkingConfig:
        if self.size > self.model_max_tokens or self.overlap >= self.size:
            raise ValueError("Require overlap < size <= model_max_tokens <= 128")
        return self


class Section(BaseModel):
    model_config = ConfigDict(frozen=True)
    heading: str | None = None
    level: int = Field(default=0, ge=0, le=6)
    text: str
    page: int | None = Field(default=None, ge=1)


class ChunkMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)
    source_id: str = Field(min_length=1)
    doc_id: int = Field(gt=0)
    version: str | None
    filename: str
    access_scope: str | None
    status: str
    sections: tuple[Section, ...] = ()
    section: str | None = None
    page: int | None = Field(default=None, ge=1)


class SectionReference(BaseModel):
    """Origin of a half-open character span in the final chunk text."""

    model_config = ConfigDict(frozen=True)
    section: str | None
    section_index: int
    page: int | None
    start_char: int
    end_char: int


class Chunk(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    source_id: str
    doc_id: int
    version: str | None
    chunk_index: int
    text: str
    access_scope: str | None
    status: str
    filename: str
    section: str | None
    section_index: int
    page: int | None
    section_refs: tuple[SectionReference, ...]
    token_count: int
    overlap_tokens: int
    config_id: str


def metadata_from_document(document: KBDocument) -> ChunkMetadata:
    """Read the M5.2 record without guessing rights, version or section labels."""
    return ChunkMetadata(
        source_id=document.source_id,
        doc_id=document.id,
        version=document.version,
        filename=document.filename,
        access_scope=document.access_scope,
        status=document.status,
        sections=tuple(Section.model_validate(s) for s in document.sections or ()),
        section=document.section,
    )


@lru_cache(maxsize=4)
def get_tokenizer(model_id: str, revision: str) -> Tokenizer:
    try:
        tokenizer = Tokenizer.from_pretrained(model_id, revision=revision)
    except Exception as exc:
        raise ChunkingError("tokenizer_unavailable") from exc
    tokenizer.no_truncation()
    tokenizer.no_padding()
    return tokenizer


def token_count(text: str, config: ChunkingConfig, *, special: bool = True) -> int:
    return len(
        get_tokenizer(config.model_id, config.revision).encode(text, add_special_tokens=special).ids
    )


def _hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def _merge_neighbor_sections(chunks: list[Chunk], config: ChunkingConfig) -> list[Chunk]:
    """Greedily pack adjacent section fragments, retaining their exact text spans.

    Never merge overlapping windows of the same section: that would duplicate body
    text. No semantic guesses or special source/heading names are involved.
    """
    merged: list[Chunk] = []
    for chunk in chunks:
        fields = chunk.model_dump(exclude={"id"})
        if merged and merged[-1].section_refs[-1].section_index != chunk.section_index:
            previous = merged[-1]
            content = previous.text + "\n\n" + chunk.text
            length = token_count(content, config)
            if length <= config.size:
                merged.pop()
                offset = len(previous.text) + 2
                refs = [ref.model_dump() for ref in previous.section_refs]
                refs.extend(
                    {
                        **ref.model_dump(),
                        "start_char": ref.start_char + offset,
                        "end_char": ref.end_char + offset,
                    }
                    for ref in chunk.section_refs
                )
                # Singular fields refer to the first section for compatibility;
                # section_refs is the complete provenance of a combined chunk.
                fields = previous.model_dump(exclude={"id"})
                fields.update(text=content, token_count=length, section_refs=refs)
        fields["chunk_index"] = len(merged)
        merged.append(Chunk.model_validate({"id": _hash(fields), **fields}))
    return merged


def chunk_document(
    text: str, metadata: ChunkMetadata, *, config: ChunkingConfig | None = None
) -> list[Chunk]:
    """Window includes repeated headings and special tokens; paragraphs are indivisible.

    Overlap repeats the longest suffix of whole paragraphs fitting the configured
    token budget. It may be smaller than requested, including zero. Oversized
    paragraphs (including table rows and long lines) fail the entire document.
    """
    config = config or ChunkingConfig()
    if not text.strip() or "\x00" in text:
        raise ChunkingError("invalid_text")
    sections = metadata.sections
    if sections:
        reconstructed = "\n\n".join(
            "\n".join(value for value in (s.heading, s.text) if value) for s in sections
        )
        if reconstructed != text:
            raise ChunkingError("sections_text_mismatch")
    else:
        # Already extracted plain text may still contain Markdown headings.
        _, extracted = extract_markdown(text.encode("utf-8"))
        sections = tuple(Section.model_validate(s) for s in extracted)
    tokenizer = get_tokenizer(config.model_id, config.revision)
    fingerprint = _hash(
        {
            "algorithm": "paragraphs-v2-neighbor-sections",
            "config": config.model_dump(),
            "tokenizer": hashlib.sha256(tokenizer.to_str().encode()).hexdigest(),
        }
    )
    chunks: list[Chunk] = []
    headings: list[tuple[int, str]] = []
    for section_index, section in enumerate(sections):
        if section.heading:
            headings = [(level, heading) for level, heading in headings if level < section.level]
            headings.append((section.level, section.heading))
        header = "\n".join(heading for _, heading in headings)
        label = " / ".join(heading for _, heading in headings) or metadata.section
        # A table, list, or condition spanning adjacent lines stays one atomic block.
        paragraphs = [p for p in section.text.split("\n\n") if p.strip()]
        # Explicit continuation cues join a condition to its preceding paragraph.
        # This is conservative structure handling, not general semantic inference.
        blocks: list[str] = []
        for paragraph in paragraphs:
            if blocks and re.match(
                r"^(?:исключени|кроме\b|за исключением\b|минимум\b|"
                r"не распространяется\b|повреждения\b)",
                paragraph.lstrip(),
                re.IGNORECASE,
            ):
                blocks[-1] += "\n\n" + paragraph
            else:
                blocks.append(paragraph)
        paragraphs = blocks
        if not paragraphs:
            # Keep heading-only leaves, but avoid separate chunks for parent headings.
            if (
                section_index + 1 < len(sections)
                and sections[section_index + 1].level > section.level
            ):
                continue
            paragraphs = [""]

        def render(parts: list[str], header: str = header) -> str:
            return "\n\n".join(part for part in [header, *parts] if part)

        for paragraph in paragraphs:
            if token_count(render([paragraph]), config) > config.size:
                raise ChunkingError(f"atomic_block_exceeds_window:section={section_index}")
        start = 0
        overlap = 0
        while start < len(paragraphs):
            end = start + 1
            while (
                end < len(paragraphs)
                and token_count(render(paragraphs[start : end + 1]), config) <= config.size
            ):
                end += 1
            content = render(paragraphs[start:end])
            fields = {
                "source_id": metadata.source_id,
                "doc_id": metadata.doc_id,
                "version": metadata.version,
                "chunk_index": len(chunks),
                "text": content,
                "access_scope": metadata.access_scope,
                "status": metadata.status,
                "filename": metadata.filename,
                "section": label,
                "section_index": section_index,
                "page": section.page or metadata.page,
                "section_refs": [
                    {
                        "section": label,
                        "section_index": section_index,
                        "page": section.page or metadata.page,
                        "start_char": 0,
                        "end_char": len(content),
                    }
                ],
                "token_count": token_count(content, config),
                "overlap_tokens": overlap,
                "config_id": fingerprint,
            }
            chunks.append(Chunk.model_validate({"id": _hash(fields), **fields}))
            if end == len(paragraphs):
                break
            next_start = end
            # Always consume at least one new paragraph; reduce overlap if necessary.
            while next_start > start + 1:
                candidate = next_start - 1
                tail = "\n\n".join(paragraphs[candidate:end])
                if token_count(tail, config, special=False) > config.overlap:
                    break
                if token_count(render(paragraphs[candidate : end + 1]), config) > config.size:
                    break
                next_start = candidate
            overlap = token_count("\n\n".join(paragraphs[next_start:end]), config, special=False)
            start = next_start
    return _merge_neighbor_sections(chunks, config)
