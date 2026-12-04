"""The owner comes from the access token, never from the request
(docs/security.md#owner-override).

A body, JSON or form, is a request model, which refuses an ``owner_id`` as it
does any unknown field, and the error envelope names the reason. This guard
covers what no model sees: the query string.
"""

from typing import Annotated

from fastapi import Query
from pydantic import AfterValidator
from pydantic_core import PydanticCustomError

from src.api.errors import OWNER_ID
from src.common.errors import OWNER_OVERRIDE_FORBIDDEN


def _owner_override(_owner_id: str) -> str:
    raise PydanticCustomError(
        OWNER_OVERRIDE_FORBIDDEN, "The owner comes from the access token."
    )


def reject_owner_override(
    _owner_id: Annotated[
        str | None,
        AfterValidator(_owner_override),
        Query(alias=OWNER_ID, include_in_schema=False),
    ] = None,
) -> None:
    """A router dependency that refuses an ``owner_id`` in the query string with
    ``422 owner_override_forbidden``.

    The refusal is a validation error of a query parameter that OpenAPI doesn't
    show, so FastAPI lists it with the body's invalid fields, and the envelope
    adds every ``owner_id`` in the body. The guard reads no body itself: one the
    route doesn't take is never read, so nothing in it can name an owner.
    """
