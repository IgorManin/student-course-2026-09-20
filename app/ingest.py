"""CLI M5.2: load Markdown, FAQ CSV, XLSX or DOCX with --manifest PATH --file RELATIVE_PATH."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from app.db.session import dispose_engine, get_sessionmaker
from app.services.markdown_ingestion import IngestionError, ingest_markdown


async def run(manifest: Path, filenames: list[str]) -> int:
    try:
        async with get_sessionmaker()() as session:
            report = await ingest_markdown(session, manifest, filenames)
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
