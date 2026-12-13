"""Anonymous search. Client identities are never CLI/user-supplied scopes."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime

from app.db.session import dispose_engine
from app.services.retrieval import AccessContext, Mode, RetrievalError, RetrievalFilters, retrieve


async def run(
    query: str, k: int, as_of: datetime | None, sources: list[str] | None, mode: Mode = "vector"
) -> int:
    try:
        filters = RetrievalFilters(source_ids=None if sources is None else tuple(sources))
        if as_of is not None:
            filters = RetrievalFilters(as_of=as_of, source_ids=filters.source_ids)
        candidates = await retrieve(
            query, k, access_context=AccessContext(), filters=filters, mode=mode
        )
        print(json.dumps({"candidates": [c.model_dump() for c in candidates]}, ensure_ascii=False))
        return 0
    except RetrievalError as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    except ValueError:
        print(json.dumps({"error": "invalid_search_input"}))
        return 1
    finally:
        await dispose_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    parser.add_argument("--source", action="append", dest="sources")
    parser.add_argument("--mode", choices=("vector", "hybrid", "rerank"), default="vector")
    args = parser.parse_args()
    return asyncio.run(run(args.query, args.k, args.as_of, args.sources, args.mode))


if __name__ == "__main__":
    raise SystemExit(main())
