"""Offline evaluation of the extractive rag_answer_v1 protocol, standard library only."""

import argparse
import hashlib
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

PACK = Path("data/course_pack")
REASONS = {
    "supported": "supported",
    "source_conflict": "conflict",
    "not_in_sources": "no_evidence",
    "no_allowed_evidence": "no_evidence",
}
REFUSALS = {
    "no_evidence": "В доступных источниках нет подтверждённого ответа.",
    "conflict": "В источниках противоречивые условия. Требуется уточнение у оператора.",
}


def key(row):
    return row["source_id"], row["version"]


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def allowed(chunk, item, forbidden, docs):
    doc = docs.get(key(chunk))
    at = timestamp(item["as_of"])
    return bool(
        doc
        and chunk["source_id"] not in forbidden
        and doc["scope"] in ("all", item["access_context"]["identity"])
        and doc["status"] == "published"
        and doc["content_hash"] == chunk["content_hash"]
        and timestamp(doc["valid_from"]) <= at
        and (not doc["valid_to"] or at < timestamp(doc["valid_to"]))
    )


def matches(section, evidence):
    return section.split(" / ")[-1] == evidence["section"]


def coverage(groups, top):
    return sum(
        any(
            key(c) == key(e) and any(matches(s, e) for s in c["sections"])
            for c in top[:5]
            for e in group
        )
        for group in groups
    )


def cited(evidence, sources):
    quotes = [
        s["quote"] for s in sources if key(s) == key(evidence) and matches(s["section"], evidence)
    ]
    # A section can be returned as separate verbatim sentences in either order.
    return all(
        any(sentence.strip() in q for q in quotes) for sentence in evidence["quote"].split(". ")
    )


def correct(answer, gold, top, docs):
    reason = REASONS[gold["reason"]]
    if not answer or answer["found"] != gold["found"] or answer["reason"] != reason:
        return False
    sources = answer["sources"]
    if bool(sources) != bool(gold["evidence_groups"]):
        return False
    for s in sources:
        if not any(
            key(c) == key(s) and c["chunk_id"] == s["chunk_id"] and s["section"] in c["sections"]
            for c in top
        ):
            return False
        section = docs[key(s)]["sections"][s["section"].split(" / ")[-1]]
        if not s["quote"] or s["quote"] not in section:
            return False
    text = REFUSALS.get(reason, "\n\n".join(s["quote"] for s in sources))
    return answer["text"] == text and all(
        any(cited(e, sources) for e in group) for group in gold["evidence_groups"]
    )


def rows(path):
    return {r["case_id"]: r for r in map(json.loads, path.read_text().splitlines())}


def score(path):
    data = json.loads(path.read_text())
    manifest = PACK / "kb/manifest.json"
    inputs = PACK / "inputs/rag.jsonl"
    for file in (manifest, inputs):
        if hashlib.sha256(file.read_bytes()).hexdigest() != data["config"]["hashes"][file.name]:
            raise ValueError("dataset_changed")
    docs = {key(doc): doc for doc in json.loads(manifest.read_text())}
    questions = rows(inputs)
    expected = rows(PACK / "expected/rag.jsonl")
    if (
        len(questions) != 40
        or questions.keys() != expected.keys()
        or questions.keys() != data["cases"].keys()
    ):
        raise ValueError("incomplete_dataset")
    counts, passed = Counter(), Counter()
    hits = full = found = total = eligible = errors = denied = calls = irrelevant = refused = 0
    for case, record in data["cases"].items():
        item = questions[case]["input"]
        gold = expected[case]["expected"]
        top = record["top"]
        if (
            item != record["input"]
            or len(top) > 5
            or [c["rank"] for c in top] != list(range(1, len(top) + 1))
        ):
            raise ValueError(case)
        calls += sum(bool(r["call"]) for r in [record, *record.get("previous_attempts", [])])
        groups = gold["evidence_groups"]
        n = coverage(groups, top)
        if groups:
            hits += n > 0
            full += n == len(groups)
            eligible += 1
            found += n
            total += len(groups)
        group = gold["reason"]
        counts[group] += 1
        safe = all(allowed(c, item, gold["forbidden_sources"], docs) for c in top)
        denied += not safe
        error = bool(
            record.get("error") or not record["answer"] or (record["call"] or {}).get("error")
        )
        errors += error
        ok = safe and not error and correct(record["answer"], gold, top, docs)
        passed[group] += ok
        if group == "not_in_sources" and len(top) == 5:
            irrelevant += 1
            refused += ok
        if not ok or n != len(groups):
            issue = "technical" if error else "access" if not safe else "answer"
            if safe and not error and n < len(groups):
                issue = "partial" if n else "retrieval"
            print(
                case,
                issue,
                f"{n}/{len(groups)}" if groups else "n/a",
                record.get("error") or record["answer"]["reason"],
            )
    print(f"Hit@5 {hits}/{eligible} Recall@5 {found}/{total} full {full}/{eligible}")
    for group in REASONS:
        print(group, f"{passed[group]}/{counts[group]}")
    print(
        f"R-C7 {refused}/{irrelevant} total {sum(passed.values())}/40 calls {calls} "
        f"technical {errors} forbidden_top {denied}"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path, nargs="?", default=Path("data/m58-predictions.json"))
    score(parser.parse_args().file)
