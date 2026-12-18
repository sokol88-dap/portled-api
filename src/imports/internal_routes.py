"""``/internal/v1``: the job API of the extraction service, as
docs/contracts/document-extraction-v1.yaml defines it (ADR-0021).

Only the extractor's client reaches it, and it stays out of ``/openapi.json``.
Every request names the contract version it was built against, and every response
the API's.
"""

from http import HTTPStatus
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Header, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.errors import ApiError
from src.api.owner_guard import reject_owner_override
from src.auth.dependencies import ServiceCallerDependency
from src.auth.identity import ServiceCaller
from src.common.clock import Clock
from src.common.errors import UNSUPPORTED_CONTRACT_VERSION
from src.db.uow import UnitOfWork
from src.imports import jobs
from src.imports.internal_schemas import ClaimRequest
from src.imports.jobs import LeaseTerms
from src.imports.object_store import OriginalStore

INTERNAL_PREFIX: Final = "/internal/v1"
CONTRACT_VERSION: Final = "1.0"
VERSION_HEADER: Final = "Portled-Contract-Version"
_MINOR = int(CONTRACT_VERSION.partition(".")[2])


def contract_version(
    version: Annotated[
        str, Header(alias=VERSION_HEADER, pattern=r"^1\.(0|[1-9][0-9]{0,3})$")
    ],
) -> None:
    """Every older minor version is served. A newer one needs a newer API."""
    if int(version.partition(".")[2]) > _MINOR:
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            UNSUPPORTED_CONTRACT_VERSION,
            f"This API serves contract {CONTRACT_VERSION}. Upgrade the API first.",
        )


def imports_internal_router(
    service_caller: ServiceCallerDependency,
    uow: UnitOfWork,
    store: OriginalStore,
    clock: Clock,
    terms: LeaseTerms,
) -> APIRouter:
    """Authenticate the service, then refuse ``owner_id``, then check the version."""
    router = APIRouter(
        prefix=INTERNAL_PREFIX,
        include_in_schema=False,
        dependencies=[
            Depends(service_caller),
            Depends(reject_owner_override),
            Depends(contract_version),
        ],
    )

    @router.post("/jobs/claim", response_model=None)
    async def claim_job(
        request: ClaimRequest,
        caller: Annotated[ServiceCaller, Depends(service_caller)],
    ) -> Response:
        """Take the oldest available job, with a new lease. ``204`` when none is."""
        claimed = await jobs.claim(uow, store, clock, terms, caller, request)
        if claimed is None:
            return Response(status_code=HTTPStatus.NO_CONTENT)
        return JSONResponse(claimed.model_dump(mode="json"))

    return router


def stamp_contract_version(app: ASGIApp) -> ASGIApp:
    """Name the API's contract version on every internal response, errors included,
    which the exception handlers build after any route has run."""

    async def with_contract_version(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_internal(_route_path(scope)):
            await app(scope, receive, send)
            return

        async def send_with_version(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).append(VERSION_HEADER, CONTRACT_VERSION)
            await send(message)

        await app(scope, receive, send_with_version)

    return with_contract_version


def _is_internal(path: str) -> bool:
    return path == INTERNAL_PREFIX or path.startswith(f"{INTERNAL_PREFIX}/")


def _route_path(scope: Scope) -> str:
    """The path as the router matches it: without the root path a server mounts
    the app under, as Starlette strips it."""
    path: str = scope["path"]
    root_path: str = scope.get("root_path", "")
    if root_path and (path == root_path or path.startswith(f"{root_path}/")):
        return path[len(root_path) :]
    return path
