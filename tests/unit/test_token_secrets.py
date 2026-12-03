"""A new token's secret stays out of every repr (docs/security.md#logging-and-secrets)."""

from datetime import UTC, datetime

from src.auth.schemas import IssuedTokenResponse
from src.auth.tokens import IssuedToken
from src.common.ids import new_id

SECRET = "plt_not-a-real-token-but-shaped-like-one-000000"
EXPIRES_AT = datetime(2027, 3, 1, 9, 0, tzinfo=UTC)


def test_an_issued_token_keeps_its_secret_out_of_its_repr() -> None:
    issued = IssuedToken(new_id(), "laptop", EXPIRES_AT, SECRET)

    assert SECRET not in repr(issued)


def test_the_issue_response_keeps_the_secret_out_of_its_repr() -> None:
    response = IssuedTokenResponse(
        id=new_id(), name="laptop", expires_at=EXPIRES_AT, token=SECRET
    )

    assert SECRET not in repr(response)
    assert response.model_dump()["token"] == SECRET
