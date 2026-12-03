"""Wire models of the authentication endpoints (docs/api.md#sign-in-tokens-and-pages)."""

import re
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)
from pydantic_core import PydanticCustomError

# An RFC 3339 date-time. The offset is left optional here, so that a timestamp
# without one gets AwareDatetime's own reason, timezone_aware.
_RFC_3339 = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})?"
)


def _in_utc(moment: datetime) -> datetime:
    return moment.astimezone(UTC)


def _rfc_3339_text(value: object) -> object:
    """Refuse anything but RFC 3339 text before Pydantic reads it: Pydantic also
    takes a number, or a string of digits, as seconds since 1970."""
    if isinstance(value, str) and _RFC_3339.fullmatch(value):
        return value
    raise PydanticCustomError(
        "invalid_timestamp",
        "Input should be an RFC 3339 timestamp, such as 2027-01-01T00:00:00Z",
    )


# Timestamps are written in UTC (docs/api.md#conventions), whatever time zone
# the client or the database connection used.
type UtcTimestamp = Annotated[AwareDatetime, AfterValidator(_in_utc)]
# A timestamp a client sends. It keeps the client's offset: moving a date near
# either end of the calendar to UTC would fail, so the expiry rule judges it
# first, and the response gives it back in UTC.
type RequestTimestamp = Annotated[AwareDatetime, BeforeValidator(_rfc_3339_text)]


class Me(BaseModel):
    """The signed-in user. ``id`` is the owner of every private row they own.

    ``csrf_token`` is given only to a session caller, so a script that uses a
    session can find the token its writes need. A Bearer caller needs none.
    """

    id: UUID
    login: str
    csrf_token: str | None = None


class TokenRequest(BaseModel):
    """``POST /auth/tokens``. Without ``expires_at`` the default lifetime applies."""

    model_config = ConfigDict(extra="forbid")

    # PostgreSQL text can't hold NUL, so a name with one is refused here.
    name: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00]*$"
        ),
    ]
    expires_at: RequestTimestamp | None = None


class IssuedTokenResponse(BaseModel):
    """The only response that holds a token's secret. The repr leaves it out."""

    id: UUID
    name: str
    expires_at: UtcTimestamp
    token: str = Field(repr=False)


class TokenListItem(BaseModel):
    """A token in ``GET /auth/tokens``. It never holds the secret. Its status is
    as of the request."""

    id: UUID
    name: str
    created_at: UtcTimestamp
    expires_at: UtcTimestamp
    revoked_at: UtcTimestamp | None
    last_used_at: UtcTimestamp | None
    status: Literal["active", "expired", "revoked"]
