"""M5.2 -> M5.3 -> M5.4. No retrieval or answer generation."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from app.db.session import dispose_engine, get_sessionmaker
from app.models import KBDocument
from app.services.indexing import IndexMetadata, reindex_document
from app.services.markdown_ingestion import IngestionError, ingest_markdown


async def run(manifest: Path, filenames: list[str]) -> int:
    try:
        async with get_sessionmaker()() as session:
            report = await ingest_markdown(session, manifest, filenames)
        for item in report["reports"]:
            if item["outcome"] != "loaded":
                continue
            try:
                async with get_sessionmaker()() as session:
                    doc = await session.get(KBDocument, item["document_id"])
                    if doc is None:
                        raise ValueError("document_deleted")
                    args = (
                        doc.source_id,
                        doc.version,
                        doc.content_hash,
                        IndexMetadata.from_document(doc),
                    )
                item["index"] = await reindex_document(*args)
            except Exception as exc:
                item["index"] = {"outcome": "error", "reason": type(exc).__name__}
                report["incomplete"] = True
        print(json.dumps(report, ensure_ascii=False))
        return 2 if report["incomplete"] else 0
    except IngestionError as exc:
        print(json.dumps({"manifest": str(manifest), "incomplete": True, "error": str(exc)}))
        return 1
    finally:
        await dispose_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--file", action="append", required=True, dest="filenames")
    args = parser.parse_args()
    return asyncio.run(run(args.manifest, args.filenames))


if __name__ == "__main__":
    raise SystemExit(main())
