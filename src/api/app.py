"""The FastAPI app factory, called by uvicorn with ``--factory``."""

from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta
from http import HTTPStatus

from fastapi import APIRouter, Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware

from src.api import errors
from src.api.documentation import documentation_router
from src.api.health import readiness_router
from src.api.local_mode import loopback_hosts_only
from src.api.openapi import (
    PUBLIC_CONTRACT_VERSION,
    error_responses,
    publish_facts_as_optional,
    publish_reason_codes,
    publish_security_schemes,
    publish_validation_errors_as_envelopes,
)
from src.api.owner_guard import reject_owner_override
from src.api.request_id import assign_request_id
from src.api.security_headers import security_headers
from src.auth.access_tokens import AccessTokenValidator
from src.auth.dependencies import (
    CurrentUserDependency,
    current_user_dependency,
    service_caller_dependency,
)
from src.auth.routes import auth_router
from src.auth.signing_keys import SigningKeys
from src.catalog.routes import catalog_router
from src.common.clock import Clock, SystemClock
from src.common.errors import (
    AssetIdentifierExists,
    AttemptMismatch,
    CandidateAlreadyLinked,
    ChunkConflict,
    ChunkOutOfOrder,
    ChunksMissing,
    CloudProcessingDisabled,
    IdempotencyKeyReused,
    ImportAlreadyCommitted,
    ImportNotInReview,
    InvalidFields,
    LeaseLost,
    NotFound,
    ObjectStoreUnavailable,
    OriginalUnavailable,
    UnresolvedItems,
)
from src.config import ApiSettings, OidcSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork
from src.imports.core.retries import RetryPolicy
from src.imports.internal_routes import (
    imports_internal_router,
    limit_request_bodies,
    stamp_contract_version,
)
from src.imports.jobs import JobQueue, LeaseTerms
from src.imports.object_store import OriginalStore, S3OriginalStore
from src.imports.routes import imports_router
from src.ledger.core.balances import OpeningExists
from src.ledger.core.corrections import StaleRevision
from src.ledger.core.invariants import (
    InsufficientQuantity,
    LotAllocationConflict,
    LotNotAvailable,
)
from src.ledger.routes import ledger_router
from src.logging import log_as_json
from src.portfolio.routes import portfolio_router

TITLE = "Portfolio Ledger"
OPENAPI_URL = "/openapi.json"


def create_app(
    settings: ApiSettings | None = None,
    clock: Clock | None = None,
    original_store: OriginalStore | None = None,
) -> FastAPI:
    """Without arguments, as uvicorn calls it, read the environment and log JSON.

    A test passes a store that fails where it needs a failure.
    """
    if settings is None:
        log_as_json()
        settings = ApiSettings()
    if clock is None:
        clock = SystemClock()
    if original_store is None:
        original_store = S3OriginalStore(settings.object_store)
    engine = create_database_engine(settings.database)
    uow = UnitOfWork(engine)
    # People and services share the validator and its signing keys (ADR-0022).
    validator = access_token_validator(settings.oidc, clock)
    current_user = current_user_dependency(
        validator, uow, settings.oidc.required_role, settings.oidc.user_clients
    )
    service_caller = service_caller_dependency(
        validator, settings.extractor.client_ids, settings.extractor.required_role
    )
    app = FastAPI(
        title=TITLE,
        version=PUBLIC_CONTRACT_VERSION,
        # Behind a prefixing proxy, Try it out must send requests under the prefix.
        servers=[{"url": settings.public_path}] if settings.public_path else None,
        docs_url=None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        # Behind a TLS-ending proxy a redirect would name http:// and leak the token.
        redirect_slashes=False,
        lifespan=disposing(engine),
        middleware=middleware(settings),
        exception_handlers={
            RequestValidationError: errors.invalid_request,
            HTTPException: errors.http_error,
            errors.ApiError: errors.api_error,
            NotFound: errors.not_found,
            InvalidFields: errors.refused_fields,
            AssetIdentifierExists: errors.asset_identifier_exists,
            IdempotencyKeyReused: errors.idempotency_key_reused,
            InsufficientQuantity: errors.insufficient_quantity,
            LotNotAvailable: errors.lot_not_available,
            LotAllocationConflict: errors.lot_allocation_conflict,
            OpeningExists: errors.opening_exists,
            StaleRevision: errors.stale_revision,
            OriginalUnavailable: errors.original_unavailable,
            ObjectStoreUnavailable: errors.object_store_unavailable,
            LeaseLost: errors.lease_lost,
            AttemptMismatch: errors.attempt_mismatch,
            ChunkConflict: errors.chunk_conflict,
            ChunkOutOfOrder: errors.chunk_out_of_order,
            ChunksMissing: errors.chunks_missing,
            CloudProcessingDisabled: errors.cloud_processing_disabled,
            ImportNotInReview: errors.import_not_in_review,
            ImportAlreadyCommitted: errors.import_already_committed,
            UnresolvedItems: errors.unresolved_items,
            CandidateAlreadyLinked: errors.candidate_already_linked,
        },
    )
    app.include_router(readiness_router(engine))
    app.include_router(
        documentation_router(
            TITLE,
            OPENAPI_URL,
            settings.oidc.swagger_client_id,
            settings.oidc.issuer,
            settings.public_path,
        )
    )
    app.include_router(
        api_v1_router(
            current_user,
            [
                auth_router(current_user),
                catalog_router(current_user, uow, clock),
                ledger_router(current_user, uow, settings.public_path),
                portfolio_router(current_user, uow),
                imports_router(
                    current_user,
                    uow,
                    original_store,
                    clock,
                    settings.max_upload_bytes,
                    settings.public_path,
                ),
            ],
        )
    )
    app.include_router(
        imports_internal_router(
            service_caller,
            JobQueue(
                uow,
                original_store,
                clock,
                LeaseTerms(
                    lease=timedelta(seconds=settings.jobs.lease_seconds),
                    presign_limit=timedelta(
                        seconds=settings.object_store.presign_seconds
                    ),
                ),
                RetryPolicy(
                    max_technical_failures=settings.jobs.max_technical_failures,
                    base_seconds=settings.jobs.retry_base_seconds,
                    max_seconds=settings.jobs.retry_max_seconds,
                ),
            ),
        )
    )
    publish_security_schemes(app, settings.oidc.issuer)
    publish_validation_errors_as_envelopes(app)
    publish_reason_codes(app)
    publish_facts_as_optional(app)
    return app


def api_v1_router(
    current_user: CurrentUserDependency, features: Iterable[APIRouter]
) -> APIRouter:
    """Authenticate, then refuse ``owner_id``, then validate, so an unauthenticated
    request gets 401 even if it names an owner (docs/security.md#owner-override)."""
    router = APIRouter(
        dependencies=[Depends(current_user), Depends(reject_owner_override)],
        responses=error_responses(HTTPStatus.UNPROCESSABLE_CONTENT),
    )
    for feature in features:
        router.include_router(feature)
    return router


def access_token_validator(oidc: OidcSettings, clock: Clock) -> AccessTokenValidator:
    keys = SigningKeys(
        discovery_url=oidc.discovery_document_url,
        issuer=oidc.issuer,
        algorithms=oidc.algorithms,
        cache_lifetime=timedelta(seconds=oidc.jwks_cache_seconds),
        timeout=oidc.http_timeout_seconds,
        clock=clock,
    )
    return AccessTokenValidator(
        keys, issuer=oidc.issuer, audience=oidc.audience, algorithms=oidc.algorithms
    )


def middleware(settings: ApiSettings) -> list[Middleware]:
    """Outermost first, so the unhandled-error 500 gets a request ID and headers."""
    stack = [
        Middleware(assign_request_id),
        Middleware(security_headers, over_https=not settings.local_http_mode),
        Middleware(stamp_contract_version),
        Middleware(limit_request_bodies),
        Middleware(errors.answer_unhandled_errors),
    ]
    if settings.local_http_mode:
        stack.append(
            Middleware(loopback_hosts_only, aliases=settings.local_host_aliases)
        )
    return stack


def disposing(
    engine: AsyncEngine,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        yield
        await engine.dispose()

    return lifespan
