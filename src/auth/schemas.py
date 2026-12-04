"""Wire models of the authentication endpoints (docs/api.md#identity)."""

from uuid import UUID

from pydantic import BaseModel


class Me(BaseModel):
    """The caller's local user. ``id`` is the owner of every private row they
    own. ``issuer`` and ``subject`` name the identity that signed in."""

    id: UUID
    issuer: str
    subject: str
