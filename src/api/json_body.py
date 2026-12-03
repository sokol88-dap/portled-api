"""JSON request bodies read only once the caller is known
(docs/security.md#identity-resolution).

FastAPI decodes a body it is told about before any dependency runs. A body that
isn't JSON would then get 422 before missing or invalid credentials get 401 or
403. An endpoint that reads its body through ``json_body`` checks the caller
first.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError


def json_body[Model: BaseModel](
    model: type[Model], identity: Callable[..., object]
) -> Callable[..., Awaitable[Model]]:
    """A dependency that parses the request body as JSON into ``model``, after
    ``identity``, the endpoint's identity dependency, has passed.

    An invalid body gets the usual 422 ``validation_error``. The endpoint also
    depends on ``identity``, and FastAPI runs it once per request.
    """

    async def parsed_body(
        _caller: Annotated[object, Depends(identity)], request: Request
    ) -> Model:
        try:
            return model.model_validate_json(await request.body())
        except ValidationError as error:
            # Located in the body, as FastAPI locates the errors of a body it
            # parses itself.
            raise RequestValidationError(
                [
                    {**detail, "loc": ("body", *detail["loc"])}
                    for detail in error.errors(include_url=False)
                ]
            ) from None

    return parsed_body


def json_request_body(model: type[BaseModel]) -> dict[str, object]:
    """The ``requestBody`` that OpenAPI shows for an endpoint that reads ``model``
    through ``json_body``, for the route's ``openapi_extra``."""
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model.model_json_schema()}},
        }
    }
