"""Refuse an ``owner_id`` in the query string, which no request model sees."""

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
    """The validator refuses any ``owner_id`` sent. No body is read here."""
