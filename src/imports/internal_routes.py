"""``/internal/v1``: the job API of the extraction service, as
docs/contracts/document-extraction-v1.yaml defines it (ADR-0021).

Only the extractor's client reaches it, and it stays out of ``/openapi.json``.
Every request names the contract version it was built against, and every response
the API's.
"""

from http import HTTPStatus
from typing import Annotated, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.errors import ApiError
from src.api.owner_guard import reject_owner_override
from src.auth.dependencies import ServiceCallerDependency
from src.auth.identity import ServiceCaller
from src.common.errors import UNSUPPORTED_CONTRACT_VERSION
from src.imports import jobs
from src.imports.internal_schemas import (
    LEASE_TOKEN_PATTERN,
    AttemptRef,
    ClaimRequest,
    DownloadUrl,
    FailRequest,
    HeartbeatRequest,
    HeartbeatResponse,
    JobContext,
)
from src.imports.jobs import JobQueue
from src.ledger.idempotency import Reply

INTERNAL_PREFIX: Final = "/internal/v1"
CONTRACT_VERSION: Final = "1.0"
VERSION_HEADER: Final = "Portled-Contract-Version"
_REPLAYED_HEADER = "Idempotent-Replayed"
_MINOR = int(CONTRACT_VERSION.partition(".")[2])
# Never logged: the redaction names it (src/logging.py).
LeaseToken = Annotated[str, Header(alias="Lease-Token", pattern=LEASE_TOKEN_PATTERN)]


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
    service_caller: ServiceCallerDependency, queue: JobQueue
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
        claimed = await jobs.claim(queue, caller, request)
        if claimed is None:
            return Response(status_code=HTTPStatus.NO_CONTENT)
        return JSONResponse(claimed.model_dump(mode="json"))

    @router.post("/jobs/{job_id}/heartbeat")
    async def heartbeat(
        job_id: UUID, request: HeartbeatRequest, token: LeaseToken
    ) -> HeartbeatResponse:
        """Renew the lease and report the phase."""
        return await jobs.heartbeat(queue, token, job_id, request)

    @router.post("/jobs/{job_id}/download-url")
    async def renew_download_url(
        job_id: UUID, request: AttemptRef, token: LeaseToken
    ) -> DownloadUrl:
        """A new presigned URL of the job's original, and a renewed lease."""
        return await jobs.renew_download_url(queue, token, job_id, request)

    @router.get("/jobs/{job_id}/context")
    async def job_context(job_id: UUID, token: LeaseToken) -> JobContext:
        """The owner's catalog and the upload's hints."""
        return await jobs.job_context(queue, token, job_id)

    @router.post("/jobs/{job_id}/fail", response_model=None)
    async def report_failure(
        job_id: UUID, request: FailRequest, token: LeaseToken, sent: Request
    ) -> JSONResponse:
        """End the lease. The API decides whether the job is tried again."""
        body = await _as_sent(sent)
        return _ended(await jobs.report_failure(queue, token, job_id, request, body))

    @router.post("/jobs/{job_id}/release", response_model=None)
    async def release_job(
        job_id: UUID, request: AttemptRef, token: LeaseToken, sent: Request
    ) -> JSONResponse:
        """Give the job back, claimable at once, with no failure counted."""
        body = await _as_sent(sent)
        return _ended(await jobs.release(queue, token, job_id, request, body))

    return router


async def _as_sent(request: Request) -> dict[str, object]:
    """The body as the extractor sent it, keys and strings unchanged: a repeated
    request is one with the same body (the contract's Idempotency)."""
    body: dict[str, object] = await request.json()
    return body


def _ended(reply: Reply) -> JSONResponse:
    """The end of a lease, as it was first sent or as stored for a repeat."""
    headers = {_REPLAYED_HEADER: "true"} if reply.replayed else None
    return JSONResponse(reply.body, status_code=reply.status_code, headers=headers)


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
