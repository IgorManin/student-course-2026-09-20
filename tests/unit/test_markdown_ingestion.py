"""Извлечение структуры Markdown без чанкинга и без текста из manifest."""

from __future__ import annotations

import pytest

from app.services.markdown_ingestion import IngestionError, extract_markdown


def test_sections_preserve_order_duplicates_and_fenced_code() -> None:
    text, sections = extract_markdown(
        b"Intro\n# FAQ\n## hours\nFirst\n```md\n## not-a-section\n```\n## hours ##\nSecond\n"
    )
    assert [part["heading"] for part in sections] == [None, "FAQ", "hours", "hours"]
    assert sections[0]["text"] == "Intro"
    assert sections[2]["text"] == "First\n```md\n## not-a-section\n```"
    assert sections[3] == {"heading": "hours", "level": 2, "text": "Second"}
    assert "First" in text and "Second" in text


@pytest.mark.parametrize(
    "raw,reason",
    [
        (b"", "empty_text"),
        (b"#\n", "empty_text"),
        (b" \n", "empty_text"),
        (b"\xff", "invalid_utf8"),
        (b"bad\x00text", "nul_in_text"),
    ],
)
def test_invalid_document_has_specific_error(raw: bytes, reason: str) -> None:
    with pytest.raises(IngestionError, match=reason):
        extract_markdown(raw)
