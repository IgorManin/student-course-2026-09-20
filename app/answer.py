"""Anonymous retrieve -> grounded answer. Exit 0 includes an explicit grounded refusal."""

import argparse
import asyncio
import json
from datetime import datetime

from app.core.llm.factory import LLMConfigurationError, close_llm_client, get_llm_client
from app.db.session import dispose_engine
from app.services.answering import PROMPT_VERSION, AnswerError, ask
from app.services.retrieval import AccessContext, RetrievalError, RetrievalFilters


async def run(query: str, k: int, as_of: datetime | None) -> int:
    try:
        # Fail before embeddings/DB/network if the generator has not been configured.
        client = get_llm_client()
        filters = RetrievalFilters() if as_of is None else RetrievalFilters(as_of=as_of)
        result = await ask(
            query, k=k, access_context=AccessContext(), filters=filters, client=client
        )
        print(
            json.dumps(
                {"answer": result.model_dump(), "prompt_version": PROMPT_VERSION},
                ensure_ascii=False,
            )
        )
        return 0
    except (LLMConfigurationError, RetrievalError, AnswerError) as exc:
        print(json.dumps({"error": str(exc), "prompt_version": PROMPT_VERSION}))
        return 2
    except ValueError:
        print(json.dumps({"error": "invalid_answer_input"}))
        return 1
    finally:
        await close_llm_client()
        await dispose_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    args = parser.parse_args()
    return asyncio.run(run(args.query, args.k, args.as_of))


if __name__ == "__main__":
    raise SystemExit(main())
