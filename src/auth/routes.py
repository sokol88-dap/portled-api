"""``/api/v1/auth``: the caller's own user (docs/api.md#identity)."""

from collections.abc import Callable
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from src.api.openapi import ACCESS_TOKEN, error_responses
from src.auth.identity import CurrentUser
from src.auth.schemas import Me

# Who is signed in depends on the token, so no cache may keep the answer.
_NOT_CACHED = {"Cache-Control": "no-store"}


def auth_router(current_user: Callable[[Request], CurrentUser]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

    @router.get(
        "/me",
        openapi_extra=ACCESS_TOKEN,
        responses=error_responses(
            HTTPStatus.UNAUTHORIZED,
            HTTPStatus.FORBIDDEN,
            HTTPStatus.SERVICE_UNAVAILABLE,
        ),
    )
    def me(
        caller: Annotated[CurrentUser, Depends(current_user)], response: Response
    ) -> Me:
        """The caller's local user, provisioned on the identity's first request."""
        response.headers.update(_NOT_CACHED)
        return Me(
            id=caller.owner_id,
            issuer=caller.identity.issuer,
            subject=caller.identity.subject,
        )

    return router
