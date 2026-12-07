"""The owner comes from the access token, never from the request: an ``owner_id``
in the query string, a JSON body or a form is refused with ``422``
(docs/security.md#owner-override)."""

from collections.abc import Iterator
from typing import TYPE_CHECKING, Annotated

import httpx2
import pytest
from fastapi import APIRouter, Form, UploadFile
from fastapi.testclient import TestClient

from src.api.app import access_token_validator, api_v1_router, create_app
from src.api.schemas import DecimalStr, RequestModel
from src.auth.dependencies import current_user_dependency
from src.common.clock import FixedClock
from src.common.ids import new_id
from src.config import ApiSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import IdentityProvider

ME = "/api/v1/auth/me"
ORDERS = "/api/v1/probe/orders"
UPLOADS = "/api/v1/probe/uploads"
OWNER_OVERRIDE = {"path": "owner_id", "reason": "owner_override_forbidden"}
# A synthetic statement, as an upload would carry one.
STATEMENT = b"date,amount\n2026-11-30,20.00\n"


class Lot(RequestModel):
    quantity: DecimalStr


class Order(RequestModel):
    lots: list[Lot]


class Upload(RequestModel):
    account_id: str | None = None
    file: UploadFile | None = None


@pytest.fixture
def probe_client(api_settings: ApiSettings, clock: FixedClock) -> Iterator[TestClient]:
    """The app, plus a feature of two probe routes that ``api_v1_router`` sets up
    as it does every ``/api/v1`` route: one takes a JSON body, and one a form.
    Their caller is authenticated as ``create_app`` authenticates it."""
    app = create_app(api_settings, clock)
    oidc = api_settings.oidc
    # An engine of the probes' own: its connections belong to the event loop
    # that the client runs the app on, so it is disposed there too.
    engine = create_database_engine(api_settings.database)
    current_user = current_user_dependency(
        access_token_validator(oidc, clock),
        UnitOfWork(engine),
        oidc.required_role,
        oidc.user_clients,
    )
    probes = APIRouter(prefix="/api/v1/probe")

    @probes.post("/orders")
    def accept_order(order: Order) -> None:
        pass

    @probes.post("/uploads")
    def accept_upload(upload: Annotated[Upload, Form()]) -> None:
        pass

    app.include_router(api_v1_router(current_user, [probes]))
    with TestClient(app) as client:
        yield client
        assert client.portal is not None
        client.portal.call(engine.dispose)


def invalid_fields(response: httpx2.Response) -> tuple[int, str, list[object]]:
    error = response.json()["error"]
    return response.status_code, error["reason"], error["fields"]


def test_an_owner_id_in_the_query_string_is_refused(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = client.get(
        ME,
        params={"owner_id": str(new_id())},
        headers=identity_provider.bearer(),
    )

    assert invalid_fields(response) == (422, "validation_error", [OWNER_OVERRIDE])


def test_without_a_token_the_answer_is_401_even_with_an_owner_id(
    client: TestClient,
) -> None:
    response = client.get(ME, params={"owner_id": str(new_id())})

    assert response.status_code == 401
    assert response.json()["error"]["reason"] == "not_authenticated"


def test_without_a_token_a_body_is_not_checked_before_the_401(
    probe_client: TestClient,
) -> None:
    response = probe_client.post(ORDERS, json={"owner_id": str(new_id())})

    assert response.status_code == 401
    assert response.json()["error"]["reason"] == "not_authenticated"


def test_the_guard_reads_no_body_that_the_route_does_not_take(
    client: TestClient, identity_provider: IdentityProvider
) -> None:
    """Nothing reads such a body, so nothing in it can name an owner. Reading it
    would only spool its files to disk."""
    response = client.request(
        "GET",
        ME,
        content=b"owner_id=x",
        headers={
            **identity_provider.bearer(),
            "Content-Type": "multipart/form-data",
        },
    )

    assert response.status_code == 200


def test_an_owner_id_in_a_json_body_is_refused(
    probe_client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = probe_client.post(
        ORDERS,
        json={"owner_id": str(new_id()), "lots": []},
        headers=identity_provider.bearer(),
    )

    assert invalid_fields(response) == (422, "validation_error", [OWNER_OVERRIDE])


def test_an_owner_id_nested_in_a_json_body_is_refused(
    probe_client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = probe_client.post(
        ORDERS,
        json={"lots": [{"quantity": "1"}, {"quantity": "2", "owner_id": "x"}]},
        headers=identity_provider.bearer(),
    )

    assert invalid_fields(response) == (
        422,
        "validation_error",
        [{"path": "lots.1.owner_id", "reason": "owner_override_forbidden"}],
    )


def test_an_owner_id_inside_an_unknown_field_is_refused(
    probe_client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = probe_client.post(
        ORDERS,
        json={"lots": [], "metadata": {"tags": [{"owner_id": str(new_id())}]}},
        headers=identity_provider.bearer(),
    )

    assert invalid_fields(response) == (
        422,
        "validation_error",
        [
            {"path": "metadata", "reason": "extra_forbidden"},
            {"path": "metadata.tags.0.owner_id", "reason": "owner_override_forbidden"},
        ],
    )


@pytest.mark.parametrize(
    ("body", "fields"),
    [
        (
            {"lots": {"owner_id": "x"}},
            [
                {"path": "lots", "reason": "list_type"},
                {"path": "lots.owner_id", "reason": "owner_override_forbidden"},
            ],
        ),
        (
            {"lots": [{"quantity": {"owner_id": "x"}}]},
            [
                {"path": "lots.0.quantity", "reason": "invalid_decimal"},
                {
                    "path": "lots.0.quantity.owner_id",
                    "reason": "owner_override_forbidden",
                },
            ],
        ),
        (
            [{"owner_id": "x"}],
            [
                {"path": "", "reason": "model_attributes_type"},
                {"path": "0.owner_id", "reason": "owner_override_forbidden"},
            ],
        ),
    ],
    ids=["object for a list", "object for a decimal", "array for the body"],
)
def test_an_owner_id_inside_a_value_of_the_wrong_type_is_refused(
    probe_client: TestClient,
    identity_provider: IdentityProvider,
    body: object,
    fields: list[dict[str, str]],
) -> None:
    response = probe_client.post(ORDERS, json=body, headers=identity_provider.bearer())

    assert invalid_fields(response) == (422, "validation_error", fields)


def test_an_owner_id_nested_deeper_than_the_recursion_limit_is_still_found(
    probe_client: TestClient, identity_provider: IdentityProvider
) -> None:
    depth = 5000
    body = '{"lots": [], "metadata": ' + "[" * depth + '{"owner_id": "x"}'
    body += "]" * depth + "}"

    response = probe_client.post(
        ORDERS,
        content=body,
        headers={**identity_provider.bearer(), "Content-Type": "application/json"},
    )

    status, reason, fields = invalid_fields(response)
    assert (status, reason, fields[0]) == (
        422,
        "validation_error",
        {"path": "metadata", "reason": "extra_forbidden"},
    )
    assert fields[1] == {
        "path": "metadata." + "0." * depth + "owner_id",
        "reason": "owner_override_forbidden",
    }


def test_an_owner_id_is_listed_with_the_other_invalid_fields(
    probe_client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = probe_client.post(
        ORDERS,
        json={"lots": [{"quantity": 1.5}], "owner_id": str(new_id())},
        headers=identity_provider.bearer(),
    )

    assert invalid_fields(response) == (
        422,
        "validation_error",
        [{"path": "lots.0.quantity", "reason": "invalid_decimal"}, OWNER_OVERRIDE],
    )


def test_an_owner_id_inside_an_owner_ids_value_is_listed_too(
    probe_client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = probe_client.post(
        ORDERS,
        json={"lots": [], "owner_id": {"owner_id": "x"}},
        headers=identity_provider.bearer(),
    )

    assert invalid_fields(response) == (
        422,
        "validation_error",
        [
            OWNER_OVERRIDE,
            {"path": "owner_id.owner_id", "reason": "owner_override_forbidden"},
        ],
    )


def test_owner_ids_in_the_query_string_and_the_body_are_all_listed(
    probe_client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = probe_client.post(
        ORDERS,
        params={"owner_id": str(new_id())},
        json={"lots": [{"quantity": "1"}], "metadata": {"owner_id": "x"}},
        headers=identity_provider.bearer(),
    )

    assert invalid_fields(response) == (
        422,
        "validation_error",
        [
            OWNER_OVERRIDE,
            {"path": "metadata", "reason": "extra_forbidden"},
            {"path": "metadata.owner_id", "reason": "owner_override_forbidden"},
        ],
    )


def test_a_key_with_a_dot_is_not_taken_for_a_listed_path(
    probe_client: TestClient, identity_provider: IdentityProvider
) -> None:
    """The key ``lots.0`` holds a second ``owner_id``, whose path reads the same
    as the one in the first lot. Both are listed, after the other fields."""
    response = probe_client.post(
        ORDERS,
        json={
            "lots": [{"quantity": "1", "owner_id": "x"}],
            "lots.0": {"owner_id": "y"},
        },
        headers=identity_provider.bearer(),
    )

    assert invalid_fields(response) == (
        422,
        "validation_error",
        [
            {"path": "lots.0", "reason": "extra_forbidden"},
            {"path": "lots.0.owner_id", "reason": "owner_override_forbidden"},
            {"path": "lots.0.owner_id", "reason": "owner_override_forbidden"},
        ],
    )


@pytest.mark.parametrize(
    ("data", "files"),
    [
        ({"owner_id": "x"}, None),
        ({"owner_id": "x"}, {"file": ("a.csv", STATEMENT)}),
        (None, {"owner_id": ("a.csv", STATEMENT)}),
    ],
    ids=["url-encoded field", "multipart field", "multipart file"],
)
def test_an_owner_id_in_a_form_is_refused(
    probe_client: TestClient,
    identity_provider: IdentityProvider,
    data: dict[str, str] | None,
    files: dict[str, tuple[str, bytes]] | None,
) -> None:
    response = probe_client.post(
        UPLOADS, data=data, files=files, headers=identity_provider.bearer()
    )

    assert invalid_fields(response) == (422, "validation_error", [OWNER_OVERRIDE])


def test_a_form_without_an_owner_id_is_accepted(
    probe_client: TestClient, identity_provider: IdentityProvider
) -> None:
    response = probe_client.post(
        UPLOADS,
        data={"account_id": str(new_id())},
        files={"file": ("a.csv", STATEMENT)},
        headers=identity_provider.bearer(),
    )

    assert response.status_code == 200
