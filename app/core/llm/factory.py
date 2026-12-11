from functools import lru_cache

from app.core.config import get_settings
from app.core.llm.openai import OpenAIClient


class LLMConfigurationError(RuntimeError):
    pass


@lru_cache(maxsize=1)
def get_llm_client() -> OpenAIClient:
    cfg = get_settings()
    if cfg.llm_provider != "openai" or not cfg.llm_model or not cfg.llm_api_key:
        raise LLMConfigurationError("llm_not_configured")
    return OpenAIClient(
        model=cfg.llm_model,
        api_key=cfg.llm_api_key,
        base_url=cfg.llm_base_url,
        timeout=cfg.llm_timeout,
        max_tokens=cfg.llm_max_tokens,
    )


async def close_llm_client() -> None:
    if get_llm_client.cache_info().currsize:
        await get_llm_client().aclose()
        get_llm_client.cache_clear()
