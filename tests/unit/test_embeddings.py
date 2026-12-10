import pytest

from app.services.embeddings import EmbeddingError, validate_vector


@pytest.mark.parametrize("vector", [[1.0], [0.0] * 384, [float("nan")] * 384, [float("inf")] * 384])
def test_invalid_vectors_are_rejected(vector: list[float]) -> None:
    with pytest.raises(EmbeddingError):
        validate_vector(vector)


def test_normalized_vector_is_accepted() -> None:
    validate_vector([1.0] + [0.0] * 383)
