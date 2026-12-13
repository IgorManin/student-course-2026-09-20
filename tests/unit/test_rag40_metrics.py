from scripts.score_rag40 import correct, coverage


def test_recall_requires_version_and_all_groups_but_allows_alternatives():
    a = {"source_id": "x", "version": "1", "section": "a"}
    b = dict(a, section="b")
    top = [dict(a, sections=["X / a"])]
    assert coverage([[dict(a, version="2")]], top) == 0
    assert coverage([[dict(a, source_id="y"), a], [b]], top) == 1
    assert coverage([[a], [b]], [*top, dict(b, sections=["X / b"])]) == 2
    assert coverage([[b]], top * 5 + [dict(b, sections=["X / b"])]) == 0


def test_errors_and_invented_text_are_not_refusals():
    gold = {"found": False, "reason": "not_in_sources", "evidence_groups": []}
    assert not correct(None, gold, [], {})
    assert not correct(dict(gold, reason="no_evidence", sources=[], text="10%"), gold, [], {})


def test_quote_must_be_in_retrieved_section():
    evidence = {"source_id": "x", "version": "1", "section": "a", "quote": "Да"}
    source = dict(evidence, chunk_id="one")
    top = [dict(source, sections=["a"])]
    gold = {"found": True, "reason": "supported", "evidence_groups": [[evidence]]}
    answer = dict(gold, text="Да", sources=[source])
    docs = {("x", "1"): {"sections": {"a": "Да"}}}
    assert correct(answer, gold, top, docs)
    assert not correct(answer, gold, [], docs)
    source["quote"] = answer["text"] = "Нет"
    assert not correct(answer, gold, top, docs)
