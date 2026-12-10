"""One CPU embedding space for both documents and queries (M4 / M5.4)."""

from __future__ import annotations

import hashlib
import json
import math
from functools import lru_cache
from importlib.metadata import version
from typing import Protocol

from app.services.chunking import ChunkingConfig, token_count

DIMENSION = 384


class EmbeddingError(ValueError):
    pass


class Embedder(Protocol):
    @property
    def fingerprint(self) -> str: ...

    def encode(self, texts: list[str]) -> list[list[float]]: ...


def validate_vector(vector: list[float]) -> None:
    if len(vector) != DIMENSION or not all(math.isfinite(x) for x in vector):
        raise EmbeddingError("invalid_vector_dimension_or_values")
    if not math.isclose(sum(x * x for x in vector), 1.0, abs_tol=0.001):
        raise EmbeddingError("vector_not_normalized")


class CPUEmbedder:
    def __init__(self) -> None:
        import torch
        from sentence_transformers import SentenceTransformer

        self.config = ChunkingConfig()
        torch.set_num_threads(2)
        self.model = SentenceTransformer(
            self.config.model_id,
            revision=self.config.revision,
            device="cpu",
            trust_remote_code=False,
        )
        if self.model.get_sentence_embedding_dimension() != DIMENSION:
            raise EmbeddingError("model_dimension_mismatch")
        self.model.max_seq_length = 128
        self.model.eval()
        self._fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "model": self.config.model_id,
                    "revision": self.config.revision,
                    "max_seq_length": 128,
                    "normalize": True,
                    "device": "cpu",
                    "libraries": {
                        name: version(name)
                        for name in ("sentence-transformers", "transformers", "torch", "tokenizers")
                    },
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    def encode(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        for text in texts:
            if not text.strip() or token_count(text, self.config) > 128:
                raise EmbeddingError("empty_or_oversized_embedding_input")
        result: list[list[float]] = self.model.encode(
            texts,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        ).tolist()
        for vector in result:
            validate_vector(vector)
        return result


@lru_cache(maxsize=1)
def get_embedder() -> CPUEmbedder:
    return CPUEmbedder()


def embed_query(text: str) -> list[float]:
    """The same model, preprocessing, normalization and revision as documents."""
    return get_embedder().encode([text])[0]
