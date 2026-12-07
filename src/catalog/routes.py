"""``/api/v1/institutions``, ``/api/v1/accounts``, ``/api/v1/assets`` and
``/api/v1/settings``: the caller's catalog and settings
(docs/api.md#catalog-and-settings)."""

from datetime import date
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.api.openapi import ACCESS_TOKEN, error_responses
from src.auth.dependencies import CurrentUserDependency
from src.auth.identity import CurrentUser
from src.catalog import service
from src.catalog.schemas import (
    Account,
    AccountChanges,
    AccountFilters,
    AccountQuery,
    Asset,
    AssetChanges,
    AssetFilters,
    Institution,
    InstitutionChanges,
    InstitutionFilters,
    NewAccount,
    NewAsset,
    NewInstitution,
    Settings,
    SettingsChanges,
)
from src.common.clock import Clock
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
# A command that sends asset identifiers also answers 409, when another asset
# has one of them.
_SENDING_IDENTIFIERS = error_responses(
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.FORBIDDEN,
    HTTPStatus.CONFLICT,
    HTTPStatus.SERVICE_UNAVAILABLE,
)
_SENDING_IDENTIFIERS_FOR_A_RECORD = error_responses(
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.FORBIDDEN,
    HTTPStatus.NOT_FOUND,
    HTTPStatus.CONFLICT,
    HTTPStatus.SERVICE_UNAVAILABLE,
)


def catalog_router(
    current_user: CurrentUserDependency, uow: UnitOfWork, clock: Clock
) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["catalog"])
    caller = Depends(current_user)

    def today() -> date:
        """The business date it is now, in UTC (docs/api.md#conventions)."""
        return clock.now().date()

    @router.get("/institutions", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def list_institutions(
        user: Annotated[CurrentUser, caller],
        filters: Annotated[InstitutionFilters, Query()],
    ) -> list[Institution]:
        """The caller's institutions, oldest first."""
        found = await service.list_institutions(uow, user.owner_id, filters)
        return [Institution.model_validate(institution) for institution in found]

    @router.post(
        "/institutions",
        status_code=HTTPStatus.CREATED,
        openapi_extra=ACCESS_TOKEN,
        responses=_AUTHENTICATED,
    )
    async def create_institution(
        user: Annotated[CurrentUser, caller], new: NewInstitution
    ) -> Institution:
        institution = await service.create_institution(uow, user.owner_id, new)
        return Institution.model_validate(institution)

    @router.get(
        "/institutions/{institution_id}",
        openapi_extra=ACCESS_TOKEN,
        responses=_ABOUT_A_RECORD,
    )
    async def get_institution(
        user: Annotated[CurrentUser, caller], institution_id: UUID
    ) -> Institution:
        institution = await service.get_institution(uow, user.owner_id, institution_id)
        return Institution.model_validate(institution)

    @router.patch(
        "/institutions/{institution_id}",
        openapi_extra=ACCESS_TOKEN,
        responses=_ABOUT_A_RECORD,
    )
    async def change_institution(
        user: Annotated[CurrentUser, caller],
        institution_id: UUID,
        changes: InstitutionChanges,
    ) -> Institution:
        institution = await service.change_institution(
            uow, user.owner_id, institution_id, changes
        )
        return Institution.model_validate(institution)

    @router.get("/accounts", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def list_accounts(
        user: Annotated[CurrentUser, caller],
        filters: Annotated[AccountFilters, Query()],
    ) -> list[Account]:
        """The caller's accounts, oldest first, each with the deposit terms in
        effect today."""
        found = await service.list_accounts(uow, user.owner_id, filters, today())
        return [Account.model_validate(account) for account in found]

    @router.post(
        "/accounts",
        status_code=HTTPStatus.CREATED,
        openapi_extra=ACCESS_TOKEN,
        responses=_ABOUT_A_RECORD,
    )
    async def create_account(
        user: Annotated[CurrentUser, caller], new: NewAccount
    ) -> Account:
        account = await service.create_account(uow, user.owner_id, new, today())
        return Account.model_validate(account)

    @router.get(
        "/accounts/{account_id}", openapi_extra=ACCESS_TOKEN, responses=_ABOUT_A_RECORD
    )
    async def get_account(
        user: Annotated[CurrentUser, caller],
        account_id: UUID,
        query: Annotated[AccountQuery, Query()],
    ) -> Account:
        """The account, with its status and the deposit terms in effect on
        ``as_of``, by default today."""
        on = today() if query.as_of is None else query.as_of
        return Account.model_validate(
            await service.get_account(uow, user.owner_id, account_id, on)
        )

    @router.patch(
        "/accounts/{account_id}", openapi_extra=ACCESS_TOKEN, responses=_ABOUT_A_RECORD
    )
    async def change_account(
        user: Annotated[CurrentUser, caller], account_id: UUID, changes: AccountChanges
    ) -> Account:
        """Change the account, or add a version of its deposit terms. The account
        comes back with the terms in effect today."""
        account = await service.change_account(
            uow, user.owner_id, account_id, changes, today()
        )
        return Account.model_validate(account)

    @router.get("/assets", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def list_assets(
        user: Annotated[CurrentUser, caller],
        filters: Annotated[AssetFilters, Query()],
    ) -> list[Asset]:
        """The caller's assets that match every filter sent, oldest first."""
        found = await service.list_assets(uow, user.owner_id, filters)
        return [Asset.model_validate(asset) for asset in found]

    @router.post(
        "/assets",
        status_code=HTTPStatus.CREATED,
        openapi_extra=ACCESS_TOKEN,
        responses=_SENDING_IDENTIFIERS,
    )
    async def create_asset(
        user: Annotated[CurrentUser, caller], new: NewAsset
    ) -> Asset:
        return Asset.model_validate(await service.create_asset(uow, user.owner_id, new))

    @router.get(
        "/assets/{asset_id}", openapi_extra=ACCESS_TOKEN, responses=_ABOUT_A_RECORD
    )
    async def get_asset(user: Annotated[CurrentUser, caller], asset_id: UUID) -> Asset:
        return Asset.model_validate(
            await service.get_asset(uow, user.owner_id, asset_id)
        )

    @router.patch(
        "/assets/{asset_id}",
        openapi_extra=ACCESS_TOKEN,
        responses=_SENDING_IDENTIFIERS_FOR_A_RECORD,
    )
    async def change_asset(
        user: Annotated[CurrentUser, caller], asset_id: UUID, changes: AssetChanges
    ) -> Asset:
        asset = await service.change_asset(uow, user.owner_id, asset_id, changes)
        return Asset.model_validate(asset)

    @router.get("/settings", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def get_settings(user: Annotated[CurrentUser, caller]) -> Settings:
        return Settings.model_validate(await service.get_settings(uow, user.owner_id))

    @router.patch("/settings", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def change_settings(
        user: Annotated[CurrentUser, caller], changes: SettingsChanges
    ) -> Settings:
        settings = await service.change_settings(uow, user.owner_id, changes)
        return Settings.model_validate(settings)

    return router
