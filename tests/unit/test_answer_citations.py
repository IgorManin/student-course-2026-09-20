"""Quote positions use the final chunk text, including headings and separators."""

import pytest

from app.services.answering import EvidenceDecision, validate_answer
from app.services.retrieval import Candidate


@pytest.mark.parametrize(
    "parts,quote,expected",
    [
        (["# Первый\nОбщие сведения.", "# Второй\nОплата картой."], "Оплата картой.", "s1"),
        (["# Первый\nОплата картой.", "# Второй\nИное."], "Оплата картой.", "s0"),
        (["# Первый\nПовтор.", "# Второй\nПовтор."], "Повтор.", None),
        (["# Первый\nУсловие.", "# Второй\nИсключение."], "Условие.\n\n# Второй", None),
        (["# Первый\nПовтор. Повтор.", "# Второй\nИное."], "Повтор.", "s0"),
        (["# Первый\nааа", "# Второй\nИное."], "аа", "s0"),
    ],
)
def test_quote_section_positions(parts, quote, expected):
    text = "\n\n".join(parts)
    refs = []
    offset = 0
    for i, part in enumerate(parts):
        refs.append(
            {
                "section": f"s{i}",
                "section_index": i,
                "page": None,
                "start_char": offset,
                "end_char": offset + len(part),
            }
        )
        offset += len(part) + 2
    candidate = Candidate(
        chunk_id="merged",
        doc_id=1,
        source_id="arbitrary-source",
        version="2",
        section="s0",
        page=None,
        section_refs=refs,
        text=text,
        score=1.0,
    )
    result = validate_answer(
        EvidenceDecision.model_validate(
            {"decision": "supported", "evidence": [{"chunk_id": "merged", "quote": quote}]}
        ),
        [candidate],
    )
    assert result.text == quote
    assert result.sources[0].section == expected
    assert result.sources[0].chunk_id == "merged"
    assert result.sources[0].section_refs == refs
