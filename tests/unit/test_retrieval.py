import pytest
from pydantic import ValidationError

from app.services.retrieval import AccessContext, RetrievalFilters


@pytest.mark.parametrize(
    "field", ["scope", "client_id", "phone", "status", "embedding_fingerprint"]
)
def test_user_filters_cannot_set_authority(field: str) -> None:
    with pytest.raises(ValidationError):
        RetrievalFilters.model_validate({field: "client:7"})


def test_naive_as_of_rejected() -> None:
    with pytest.raises(ValidationError):
        RetrievalFilters(as_of="2026-12-10T00:00:00")


def test_access_context_requires_valid_server_identity() -> None:
    assert AccessContext().scope is None
    assert AccessContext(7).scope == "client:7"
    with pytest.raises(ValueError):
        AccessContext(True)
