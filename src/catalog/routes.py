"""``/api/v1/institutions`` and ``/api/v1/accounts``: the caller's catalog
(docs/api.md#catalog-and-settings)."""

from collections.abc import Callable
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request

from src.api.openapi import ACCESS_TOKEN, error_responses
from src.auth.identity import CurrentUser
from src.catalog import service
from src.catalog.schemas import (
    Account,
    AccountChanges,
    AccountFilters,
    Institution,
    InstitutionChanges,
    InstitutionFilters,
    NewAccount,
    NewInstitution,
)
from src.db.uow import UnitOfWork

_AUTHENTICATED = error_responses(
    HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.SERVICE_UNAVAILABLE
)
# A route about one record, or whose command refers to one, also answers 404.
_ABOUT_A_RECORD = error_responses(
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.FORBIDDEN,
    HTTPStatus.NOT_FOUND,
    HTTPStatus.SERVICE_UNAVAILABLE,
)


def catalog_router(
    current_user: Callable[[Request], CurrentUser], uow: UnitOfWork
) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["catalog"])
    caller = Depends(current_user)

    @router.get("/institutions", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    def list_institutions(
        user: Annotated[CurrentUser, caller],
        filters: Annotated[InstitutionFilters, Query()],
    ) -> list[Institution]:
        """The caller's institutions, oldest first."""
        found = service.list_institutions(uow, user.owner_id, filters)
        return [Institution.model_validate(institution) for institution in found]

    @router.post(
        "/institutions",
        status_code=HTTPStatus.CREATED,
        openapi_extra=ACCESS_TOKEN,
        responses=_AUTHENTICATED,
    )
    def create_institution(
        user: Annotated[CurrentUser, caller], new: NewInstitution
    ) -> Institution:
        institution = service.create_institution(uow, user.owner_id, new)
        return Institution.model_validate(institution)

    @router.get(
        "/institutions/{institution_id}",
        openapi_extra=ACCESS_TOKEN,
        responses=_ABOUT_A_RECORD,
    )
    def get_institution(
        user: Annotated[CurrentUser, caller], institution_id: UUID
    ) -> Institution:
        institution = service.get_institution(uow, user.owner_id, institution_id)
        return Institution.model_validate(institution)

    @router.patch(
        "/institutions/{institution_id}",
        openapi_extra=ACCESS_TOKEN,
        responses=_ABOUT_A_RECORD,
    )
    def change_institution(
        user: Annotated[CurrentUser, caller],
        institution_id: UUID,
        changes: InstitutionChanges,
    ) -> Institution:
        institution = service.change_institution(
            uow, user.owner_id, institution_id, changes
        )
        return Institution.model_validate(institution)

    @router.get("/accounts", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    def list_accounts(
        user: Annotated[CurrentUser, caller],
        filters: Annotated[AccountFilters, Query()],
    ) -> list[Account]:
        """The caller's accounts, oldest first."""
        found = service.list_accounts(uow, user.owner_id, filters)
        return [Account.model_validate(account) for account in found]

    @router.post(
        "/accounts",
        status_code=HTTPStatus.CREATED,
        openapi_extra=ACCESS_TOKEN,
        responses=_ABOUT_A_RECORD,
    )
    def create_account(
        user: Annotated[CurrentUser, caller], new: NewAccount
    ) -> Account:
        return Account.model_validate(service.create_account(uow, user.owner_id, new))

    @router.get(
        "/accounts/{account_id}", openapi_extra=ACCESS_TOKEN, responses=_ABOUT_A_RECORD
    )
    def get_account(user: Annotated[CurrentUser, caller], account_id: UUID) -> Account:
        return Account.model_validate(
            service.get_account(uow, user.owner_id, account_id)
        )

    @router.patch(
        "/accounts/{account_id}", openapi_extra=ACCESS_TOKEN, responses=_ABOUT_A_RECORD
    )
    def change_account(
        user: Annotated[CurrentUser, caller], account_id: UUID, changes: AccountChanges
    ) -> Account:
        account = service.change_account(uow, user.owner_id, account_id, changes)
        return Account.model_validate(account)

    return router
