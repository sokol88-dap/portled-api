"""The caller's uploads, imports and originals (docs/api.md#documents-and-review)."""

from collections.abc import Mapping
from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import TypeAdapter, ValidationError

from src.api.openapi import (
    ACCESS_TOKEN,
    conflict_responses,
    error_responses,
    object_store_responses,
)
from src.api.pagination import CursorPagination, Page
from src.api.schemas import IdempotencyKey, UtcTimestamp
from src.auth.dependencies import CurrentUserDependency
from src.auth.identity import CurrentUser
from src.common.clock import Clock
from src.common.errors import (
    CANDIDATE_ALREADY_LINKED,
    EMPTY_FILE,
    IDEMPOTENCY_KEY_REUSED,
    IMPORT_ALREADY_COMMITTED,
    IMPORT_NOT_IN_REVIEW,
    INSUFFICIENT_QUANTITY,
    LOT_ALLOCATION_CONFLICT,
    MISSING,
    ORIGINAL_UNAVAILABLE,
    STALE_REVISION,
    UNRESOLVED_ITEMS,
)
from src.db.uow import UnitOfWork
from src.imports import commit, review, schemas, service
from src.imports.core.checks import ItemIssue
from src.imports.core.matching import Candidate, ProposedDecision
from src.imports.core.results import Position
from src.imports.core.stages import public_stage
from src.imports.drafts import AccountRef, StoredItem
from src.imports.object_store import OriginalStore
from src.imports.repository import Import
from src.imports.uploads import (
    FILE_FIELD,
    OCTET_STREAM,
    SpooledFile,
    SpooledForm,
    spooled_form,
)

_AUTHENTICATED = error_responses(
    HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.SERVICE_UNAVAILABLE
)
_ABOUT_A_RECORD = error_responses(
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.FORBIDDEN,
    HTTPStatus.NOT_FOUND,
    HTTPStatus.SERVICE_UNAVAILABLE,
)
_REPLAYED_HEADER = "Idempotent-Replayed"
_REPLAY_HEADERS = {
    _REPLAYED_HEADER: {
        "description": "Sent only when an Idempotency-Key replays the first response.",
        "schema": {"type": "string", "enum": ["true"]},
    }
}
_UPLOADED: dict[int | str, dict[str, object]] = {
    **error_responses(
        HTTPStatus.BAD_REQUEST,
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.NOT_FOUND,
        HTTPStatus.CONTENT_TOO_LARGE,
    ),
    **conflict_responses(IDEMPOTENCY_KEY_REUSED),
    **object_store_responses(),
    service.ACCEPTED.value: {
        "description": "The import made for the upload, or the one first made for"
        " this Idempotency-Key.",
        "headers": {
            "Location": {
                "description": "The import's address.",
                "schema": {"type": "string"},
            },
            **_REPLAY_HEADERS,
        },
    },
}
_DOWNLOADED: dict[int | str, dict[str, object]] = {
    **_ABOUT_A_RECORD,
    **conflict_responses(ORIGINAL_UNAVAILABLE),
    **object_store_responses(),
    HTTPStatus.OK.value: {
        "description": "The original bytes, as they were uploaded.",
        "content": {OCTET_STREAM: {"schema": {"type": "string", "format": "binary"}}},
    },
}
_REVIEWED = {
    **_ABOUT_A_RECORD,
    **conflict_responses(
        IMPORT_NOT_IN_REVIEW, STALE_REVISION, CANDIDATE_ALREADY_LINKED
    ),
}
_QUEUED_AGAIN = {
    **_ABOUT_A_RECORD,
    **conflict_responses(IMPORT_NOT_IN_REVIEW, STALE_REVISION, ORIGINAL_UNAVAILABLE),
}
_COMMITTED: dict[int | str, dict[str, object]] = {
    **_ABOUT_A_RECORD,
    **conflict_responses(
        IDEMPOTENCY_KEY_REUSED,
        IMPORT_ALREADY_COMMITTED,
        IMPORT_NOT_IN_REVIEW,
        STALE_REVISION,
        UNRESOLVED_ITEMS,
        INSUFFICIENT_QUANTITY,
        LOT_ALLOCATION_CONFLICT,
    ),
    commit.COMMITTED.value: {
        "description": "What the commit did, or what it first did for this"
        " Idempotency-Key.",
        "headers": _REPLAY_HEADERS,
    },
}
_UPLOAD_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": [FILE_FIELD],
                "properties": {
                    FILE_FIELD: {"type": "string", "format": "binary"},
                    **schemas.UploadForm.model_json_schema()["properties"],
                },
            }
        }
    },
}
# A download names the file only as an attachment: a browser never renders it.
# The content type of each format extraction detects. Before it has, the bytes are
# served as they are, as octets.
CONTENT_TYPES: dict[str | None, str] = {
    "csv": "text/csv",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pdf": "application/pdf",
}
_ORIGINAL_HEADERS = {
    "Content-Disposition": "attachment",
    "Cache-Control": "private, no-store",
}


def imports_router(
    current_user: CurrentUserDependency,
    uow: UnitOfWork,
    store: OriginalStore,
    clock: Clock,
    max_upload_bytes: int,
    public_path: str,
) -> APIRouter:
    """``public_path`` is the prefix a proxy serves the API under, which the links to
    an import name."""
    router = APIRouter(prefix="/api/v1", tags=["imports"])
    caller = Depends(current_user)
    # A cursor holds a time as the API writes one: in UTC.
    pagination = CursorPagination(TypeAdapter(tuple[UtcTimestamp, UUID]))
    item_pagination = CursorPagination(TypeAdapter(tuple[Position, UUID]))
    imports_url = f"{public_path}/api/v1/imports"

    def shown(found: Import, now: datetime) -> schemas.Import:
        return schemas.Import(
            id=found.id,
            stage=public_stage(
                found.stage, found.lease_expires_at, now, extracted=found.extracted
            ),
            revision=found.revision,
            account_id=found.account_id,
            language=found.language,
            original_filename=found.original_filename,
            size_bytes=found.file.size_bytes,
            duplicate_of_id=found.duplicate_of_id,
            failure_reason=found.failure_reason,
            failure_detail=found.failure_detail,
            committed_at=found.committed_at,
            commit_result=None
            if found.commit_result is None
            else schemas.CommitResult.model_validate(found.commit_result),
            queued_at=found.queued_at,
            file_url=f"{imports_url}/{found.id}/file",
            progress=schemas.ImportProgress(chunks_saved=found.chunks_saved),
        )

    @router.post(
        "/imports",
        status_code=service.ACCEPTED,
        response_model=schemas.ImportAccepted,
        openapi_extra={**ACCESS_TOKEN, "requestBody": _UPLOAD_BODY},
        responses=_UPLOADED,
    )
    async def upload(
        request: Request,
        user: Annotated[CurrentUser, caller],
        idempotency_key: Annotated[
            IdempotencyKey | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> JSONResponse:
        """Upload a statement as the multipart part ``file``, with an optional
        ``account_id`` and ``language`` (ISO 639-1) as hints. The answer comes once
        the original is stored and its import is queued, whether or not the
        extraction service runs. A file over the size limit is refused as it
        arrives. A retry with the same ``Idempotency-Key`` and the same file and
        fields gets the first response again, with ``Idempotent-Replayed: true``."""
        async with spooled_form(
            request.headers.get("content-type", ""), request.stream(), max_upload_bytes
        ) as form:
            fields, spooled = _upload_form(form)
            reply = await service.upload(
                uow, store, clock, user.owner_id, fields, spooled, idempotency_key
            )
        headers = {"Location": f"{imports_url}/{reply.body['import_id']}"}
        if reply.replayed:
            headers[_REPLAYED_HEADER] = "true"
        return JSONResponse(reply.body, status_code=reply.status_code, headers=headers)

    @router.get("/imports", openapi_extra=ACCESS_TOKEN, responses=_AUTHENTICATED)
    async def list_imports(
        user: Annotated[CurrentUser, caller],
        filters: Annotated[schemas.ImportFilters, Query()],
    ) -> Page[schemas.Import]:
        """The caller's imports that match every filter sent, by ``queued_at``, then
        ID, in ``order``: oldest first, or newest first."""
        after = (
            None
            if filters.cursor is None
            else pagination.decode(filters.cursor, filters.order)
        )
        now = clock.now()
        found = await service.list_imports(uow, user.owner_id, filters, after, now)
        page = pagination.page(
            found,
            filters.limit,
            lambda item: (item.queued_at, item.id),
            filters.order,
        )
        return Page(
            items=[shown(item, now) for item in page.items],
            next_cursor=page.next_cursor,
        )

    @router.get(
        "/imports/{import_id}", openapi_extra=ACCESS_TOKEN, responses=_ABOUT_A_RECORD
    )
    async def get_import(
        user: Annotated[CurrentUser, caller], import_id: UUID
    ) -> schemas.Import:
        """The import's stage and revision, its hints, and its failure if it failed.
        A job that no extraction service holds now is shown as queued."""
        return shown(
            await service.get_import(uow, user.owner_id, import_id), clock.now()
        )

    @router.get(
        "/imports/{import_id}/items",
        openapi_extra=ACCESS_TOKEN,
        responses=_ABOUT_A_RECORD,
    )
    async def list_items(
        user: Annotated[CurrentUser, caller],
        import_id: UUID,
        filters: Annotated[schemas.ItemFilters, Query()],
    ) -> Page[schemas.Item]:
        """The draft items of the import's current extraction that match every filter
        sent, in the document's order: what was extracted and what the owner edited,
        with the evidence, the issues, the matching candidates, and the proposed and
        the owner's decision. With ``status=withdrawn``, the items that extracting
        the import again no longer found."""
        after = (
            None if filters.cursor is None else item_pagination.decode(filters.cursor)
        )
        found, refs = await review.list_items(
            uow, user.owner_id, import_id, filters, after
        )
        page = item_pagination.page(
            found, filters.limit, lambda item: (item.seq, item.id)
        )
        return Page(
            items=[_item(item, refs) for item in page.items],
            next_cursor=page.next_cursor,
        )

    @router.patch(
        "/imports/{import_id}/items/{item_id}",
        openapi_extra=ACCESS_TOKEN,
        responses=_REVIEWED,
    )
    async def change_item(
        user: Annotated[CurrentUser, caller],
        import_id: UUID,
        item_id: UUID,
        change: schemas.ItemChange,
    ) -> schemas.ReviewedItem:
        """Edit the item's fields, map its account in the whole import, or decide on
        it: ``create`` a record, ``link`` it to an existing one, or ``skip`` it with
        a reason. A decision on a leg of a joined pair is the pair's. Raises the
        import's revision by one, and checks and matches again what the change
        reaches."""
        changed = await review.change_item(
            uow, user.owner_id, import_id, item_id, change
        )
        return schemas.ReviewedItem(
            revision=changed.revision,
            item=_item(changed.item, changed.refs),
            affected=[_item(item, changed.refs) for item in changed.affected],
        )

    @router.post(
        "/imports/{import_id}/commit",
        status_code=commit.COMMITTED,
        response_model=schemas.Committed,
        openapi_extra=ACCESS_TOKEN,
        responses=_COMMITTED,
    )
    async def commit_import(
        user: Annotated[CurrentUser, caller],
        import_id: UUID,
        request: schemas.CommitRequest,
        idempotency_key: Annotated[
            IdempotencyKey | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> JSONResponse:
        """Post the reviewed import: all of it or nothing, and once. An item without
        a decision takes its proposal if it is clear: it has one, and no blocking
        issue. ``409 unresolved_items`` lists the items that need a decision, or
        whose proposal the owner's records no longer bear out: the import then has
        new proposals and a new revision. A field an item lacks, or the ledger
        refuses, is named as ``items.<item_id>.<field>``. A retry with the same
        ``Idempotency-Key`` and body gets the first response again, with
        ``Idempotent-Replayed: true``."""
        reply = await commit.commit(
            uow, clock, user.owner_id, import_id, request, idempotency_key
        )
        return JSONResponse(
            reply.body,
            status_code=reply.status_code,
            headers={_REPLAYED_HEADER: "true"} if reply.replayed else None,
        )

    @router.post(
        "/imports/{import_id}/reextract",
        status_code=service.ACCEPTED,
        openapi_extra=ACCESS_TOKEN,
        responses=_QUEUED_AGAIN,
    )
    async def reextract_import(
        user: Annotated[CurrentUser, caller],
        import_id: UUID,
        request: schemas.ReextractRequest,
    ) -> schemas.ImportAccepted:
        """Extract an import in review again. It waits in the queue, without items,
        until the extraction service has done so. Then each item that is unchanged
        has its decision and edits again, and one that changed needs a new decision.
        The import has a new revision."""
        return await service.reextract(uow, clock, user.owner_id, import_id, request)

    @router.get(
        "/imports/{import_id}/file",
        response_class=StreamingResponse,
        openapi_extra=ACCESS_TOKEN,
        responses=_DOWNLOADED,
    )
    async def download_original(
        user: Annotated[CurrentUser, caller], import_id: UUID
    ) -> StreamingResponse:
        """The import's original bytes, streamed from private storage as an
        attachment. A missing or damaged original gets ``409
        original_unavailable``."""
        original = await service.original(uow, store, user.owner_id, import_id)
        return StreamingResponse(
            original.chunks,
            # As a header, so no charset is added: a statement's encoding is
            # its own.
            headers={
                **_ORIGINAL_HEADERS,
                "Content-Type": CONTENT_TYPES.get(
                    original.detected_format, OCTET_STREAM
                ),
                "Content-Length": str(original.size),
            },
        )

    return router


def _item(item: StoredItem, refs: Mapping[str, AccountRef]) -> schemas.Item:
    decision = None
    if item.decision is not None:
        decision = schemas.ItemDecision.model_validate(item, from_attributes=True)

    def account(name: str) -> schemas.AccountMapping | None:
        ref = item.stated(name)
        if ref is None:
            return None
        # An item may name an account that the document's list of them lacks.
        named = refs.get(ref, AccountRef(ref, None, None, None))
        return schemas.AccountMapping.model_validate(named, from_attributes=True)

    return schemas.Item(
        id=item.id,
        seq=item.seq,
        status=item.status,
        fields=schemas.ItemFields.model_validate(item.fields),
        edits=item.edits,
        account=account("account_ref"),
        counter_account=account("counter_account_ref"),
        evidence=[
            schemas.Evidence.model_validate(each, from_attributes=True)
            for each in item.evidence
        ],
        issues=[ItemIssue.model_validate(issue) for issue in item.issues],
        candidates=[Candidate.model_validate(each) for each in item.candidates],
        proposal=None
        if item.proposal is None
        else ProposedDecision.model_validate(item.proposal),
        decision=decision,
        changed_since_revision=item.changed_since_revision,
    )


def _upload_form(form: SpooledForm) -> tuple[schemas.UploadForm, SpooledFile]:
    """Refuse every invalid field and the file's problem together, as one 422."""
    file_errors = _file_errors(form.file)
    try:
        fields = schemas.UploadForm.model_validate(form.fields)
    except ValidationError as invalid:
        in_body = [
            {**error, "loc": ("body", *error["loc"])} for error in invalid.errors()
        ]
        raise RequestValidationError([*in_body, *file_errors]) from None
    if form.file is None or file_errors:
        raise RequestValidationError(file_errors)
    return fields, form.file


def _file_errors(file: SpooledFile | None) -> list[dict[str, Any]]:
    if file is None:
        return [_file_error(MISSING, "Send the statement as the part file.")]
    if file.size == 0:
        return [_file_error(EMPTY_FILE, "The file is empty.")]
    return []


def _file_error(reason: str, message: str) -> dict[str, Any]:
    return {"type": reason, "loc": ("body", FILE_FIELD), "msg": message, "input": None}
