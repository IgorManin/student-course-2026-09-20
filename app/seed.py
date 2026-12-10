"""CLI M5.1: python -m app.seed [--reference-dir PATH]. JSON-отчёт в stdout."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from app.db.session import dispose_engine, get_sessionmaker
from app.services.reference_import import ImportFormatError, import_batches, prepare_batch

DEFAULT_REFERENCE = Path(__file__).resolve().parents[1] / "data/course_pack/reference"


async def seed(reference_dir: Path) -> int:
    # Прочитать и проверить все файлы до первой записи; испорченный JSON не даёт полупартию.
    batches = [
        prepare_batch("clients", reference_dir / "clients.json"),
        prepare_batch("price", reference_dir / "price.json"),
        prepare_batch("zones", reference_dir / "zones.json"),
    ]
    try:
        async with get_sessionmaker()() as session, session.begin():
            reports = await import_batches(session, batches)
    finally:
        await dispose_engine()
    incomplete = any(report["incomplete"] for report in reports)
    print(
        json.dumps(
            {"committed": True, "incomplete": incomplete, "reports": reports}, ensure_ascii=False
        )
    )
    return 2 if incomplete else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference-dir", type=Path, default=DEFAULT_REFERENCE)
    args = parser.parse_args()
    try:
        return asyncio.run(seed(args.reference_dir))
    except ImportFormatError as exc:
        print(json.dumps({"committed": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    except SQLAlchemyError:
        # SQL-ошибка может содержать значения контактов; не выводим её вместе с отчётом.
        print(json.dumps({"committed": False, "error": "database_error"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
