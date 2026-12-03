"""Wire models of the authentication endpoints (docs/api.md#sign-in-tokens-and-pages)."""

from uuid import UUID

from pydantic import BaseModel


class Me(BaseModel):
    """The signed-in user. ``id`` is the owner of every private row they own."""

    id: UUID
    login: str
