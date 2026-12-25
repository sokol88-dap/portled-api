"""``POST /imports`` and the import reads (docs/import-pipeline.md#intake-and-object-storage)."""

import socket
import tempfile
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, BinaryIO
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from src.api.app import create_app
from src.api.pagination import CursorPagination
from src.common.clock import FixedClock
from src.common.ids import OwnerId, new_id
from src.config import ApiSettings
from src.imports import uploads

if TYPE_CHECKING:
    from conftest import IdentityProvider, OpenClient, OwnerStorage, Serve

IMPORTS = "/api/v1/imports"
ACCOUNTS = "/api/v1/accounts"
ME = "/api/v1/auth/me"
STATEMENT = b"date,amount\n2026-11-30,20.00\n"
WALLET = {"kind": "wallet", "label": "Wallet", "tracking_mode": "ledger"}


def upload(
    client: TestClient,
    headers: dict[str, str],
    content: bytes = STATEMENT,
    data: dict[str, str] | None = None,
) -> httpx2.Response:
    return client.post(
        IMPORTS,
        files={"file": ("statement.csv", content, "text/csv")},
        data=data,
        headers=headers,
    )


def accepted(response: httpx2.Response) -> str:
    assert response.status_code == 202, response.text
    import_id: str = response.json()["import_id"]
    return import_id


def owner_of(client: TestClient, headers: dict[str, str]) -> OwnerId:
    return OwnerId(UUID(client.get(ME, headers=headers).json()["id"]))


def error_of(response: httpx2.Response) -> tuple[int, str, list[dict[str, str]]]:
    error = response.json()["error"]
    return response.status_code, error["reason"], error["fields"]


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


def test_an_upload_gets_202_with_its_location_and_a_queued_import(
    client: TestClient, alice: dict[str, str]
) -> None:
    response = upload(client, alice)

    import_id = accepted(response)
    assert response.json() == {"import_id": import_id, "stage": "queued"}
    assert response.headers["Location"] == f"{IMPORTS}/{import_id}"
    assert client.get(f"{IMPORTS}/{import_id}", headers=alice).json() == {
        "id": import_id,
        "stage": "queued",
        "revision": 1,
        "account_id": None,
        "language": None,
        "original_filename": "statement.csv",
        "size_bytes": len(STATEMENT),
        "duplicate_of_id": None,
        "failure_reason": None,
        "failure_detail": None,
        "committed_at": None,
        "commit_result": None,
        "queued_at": "2026-12-01T09:00:00Z",
        "file_url": f"{IMPORTS}/{import_id}/file",
        "progress": {"chunks_saved": 0},
    }


def test_the_uploaded_bytes_download_back(
    client: TestClient, alice: dict[str, str]
) -> None:
    import_id = accepted(upload(client, alice))

    response = client.get(f"{IMPORTS}/{import_id}/file", headers=alice)

    assert (response.status_code, response.content) == (200, STATEMENT)


def test_an_upload_keeps_its_account_and_language(
    client: TestClient, alice: dict[str, str]
) -> None:
    account = client.post(ACCOUNTS, json=WALLET, headers=alice).json()

    import_id = accepted(
        upload(client, alice, data={"account_id": account["id"], "language": "ka"})
    )

    found = client.get(f"{IMPORTS}/{import_id}", headers=alice).json()
    assert (found["account_id"], found["language"]) == (account["id"], "ka")


def test_under_a_path_prefix_the_links_name_it(
    open_client: OpenClient, api_settings: ApiSettings, alice: dict[str, str]
) -> None:
    """The proxy strips the prefix, so the app is called at its own paths."""
    settings = api_settings.model_copy(
        update={"public_url": "https://ledger.example/ledger"}
    )
    client = open_client(settings)
    imports = f"https://ledger.example{IMPORTS}"

    response = client.post(
        imports, files={"file": ("statement.csv", STATEMENT)}, headers=alice
    )

    import_id = accepted(response)
    location = f"/ledger{IMPORTS}/{import_id}"
    assert response.headers["Location"] == location
    found = client.get(f"{imports}/{import_id}", headers=alice).json()
    assert found["file_url"] == f"{location}/file"


async def test_a_reupload_of_the_same_bytes_is_a_new_import_of_the_same_file(
    client: TestClient, alice: dict[str, str], owner_storage: OwnerStorage
) -> None:
    first = accepted(upload(client, alice))

    second = accepted(upload(client, alice))

    found = client.get(f"{IMPORTS}/{second}", headers=alice).json()
    assert found["duplicate_of_id"] == first
    owner = owner_of(client, alice)
    assert list((await owner_storage.files(owner)).values()) == ["stored"]
    assert len(await owner_storage.objects(owner)) == 1


async def test_a_file_over_the_limit_gets_413_before_the_whole_body_is_read(
    api_settings: ApiSettings,
    serve: Serve,
    client: TestClient,
    alice: dict[str, str],
    owner_storage: OwnerStorage,
) -> None:
    """Sent over a socket, which stops halfway: TestClient would send the whole body
    before the app ran."""
    settings = api_settings.model_copy(update={"max_upload_bytes": 1024})
    head = (
        b"--portled\r\n"
        b'Content-Disposition: form-data; name="file"; filename="big.csv"\r\n\r\n'
    )
    request = (
        f"POST {IMPORTS} HTTP/1.1\r\n"
        "Host: ledger.example\r\n"
        f"Authorization: {alice['Authorization']}\r\n"
        "Content-Type: multipart/form-data; boundary=portled\r\n"
        "Content-Length: 10000000\r\n\r\n"
    ).encode()

    with (
        serve(create_app(settings)) as base_url,
        socket.create_connection(
            ("127.0.0.1", int(base_url.rpartition(":")[2])), timeout=10
        ) as connection,
    ):
        connection.sendall(request + head + b"x" * 4096)
        status_line = connection.recv(64).split(b"\r\n")[0]

    assert status_line.startswith(b"HTTP/1.1 413 ")
    owner = owner_of(client, alice)
    assert await owner_storage.files(owner) == {}
    assert await owner_storage.objects(owner) == []


def test_the_reason_for_a_file_over_the_limit_is_file_too_large(
    open_client: OpenClient, api_settings: ApiSettings, alice: dict[str, str]
) -> None:
    client = open_client(api_settings.model_copy(update={"max_upload_bytes": 1024}))

    response = upload(client, alice, b"x" * 1025)

    assert error_of(response) == (413, "file_too_large", [])


async def test_an_empty_file_gets_422_and_stores_nothing(
    client: TestClient, alice: dict[str, str], owner_storage: OwnerStorage
) -> None:
    response = upload(client, alice, b"")

    assert error_of(response) == (
        422,
        "validation_error",
        [{"path": "file", "reason": "empty_file"}],
    )
    assert await owner_storage.files(owner_of(client, alice)) == {}


def test_an_upload_without_a_file_gets_422(
    client: TestClient, alice: dict[str, str]
) -> None:
    response = client.post(IMPORTS, data={"language": "en"}, headers=alice)

    assert error_of(response) == (
        422,
        "validation_error",
        [{"path": "file", "reason": "missing"}],
    )


def test_fields_are_checked_with_the_file(
    client: TestClient, alice: dict[str, str]
) -> None:
    response = upload(
        client,
        alice,
        data={"account_id": "not-an-id", "language": "english", "bank": "Bank A"},
    )

    assert error_of(response) == (
        422,
        "validation_error",
        [
            {"path": "account_id", "reason": "uuid_parsing"},
            {"path": "language", "reason": "string_pattern_mismatch"},
            {"path": "bank", "reason": "extra_forbidden"},
        ],
    )


@pytest.mark.parametrize("as_file", [False, True], ids=["field", "file"])
async def test_an_owner_id_in_an_upload_gets_422_and_stores_nothing(
    client: TestClient,
    alice: dict[str, str],
    owner_storage: OwnerStorage,
    as_file: bool,
) -> None:
    other_owner = str(new_id())
    response = client.post(
        IMPORTS,
        data=None if as_file else {"owner_id": other_owner},
        files={
            "file": ("statement.csv", STATEMENT),
            **({"owner_id": ("owner.txt", other_owner.encode())} if as_file else {}),
        },
        headers=alice,
    )

    assert error_of(response) == (
        422,
        "validation_error",
        [{"path": "owner_id", "reason": "owner_override_forbidden"}],
    )
    assert await owner_storage.files(owner_of(client, alice)) == {}


async def test_another_owners_account_gets_404_and_stores_nothing(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    owner_storage: OwnerStorage,
) -> None:
    alices_account = client.post(ACCOUNTS, json=WALLET, headers=alice).json()

    response = upload(client, boris, data={"account_id": alices_account["id"]})

    assert (response.status_code, response.json()["error"]["reason"]) == (
        404,
        "not_found",
    )
    owner = owner_of(client, boris)
    assert await owner_storage.files(owner) == {}
    assert await owner_storage.objects(owner) == []


def test_an_upload_without_a_token_gets_401(client: TestClient) -> None:
    response = client.post(IMPORTS, files={"file": ("statement.csv", STATEMENT)})

    assert response.status_code == 401


def test_boris_gets_404_for_alices_import(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    import_id = accepted(upload(client, alice))

    response = client.get(f"{IMPORTS}/{import_id}", headers=boris)

    assert (response.status_code, response.json()["error"]["reason"]) == (
        404,
        "not_found",
    )


def test_the_list_holds_only_the_callers_imports_and_filters_them(
    client: TestClient, alice: dict[str, str], boris: dict[str, str]
) -> None:
    account = client.post(ACCOUNTS, json=WALLET, headers=alice).json()
    unmapped = accepted(upload(client, alice))
    mapped = accepted(upload(client, alice, data={"account_id": account["id"]}))
    accepted(upload(client, boris))

    def listed(**params: str) -> list[str]:
        found = client.get(IMPORTS, params=params, headers=alice).json()
        return [item["id"] for item in found["items"]]

    assert listed() == [unmapped, mapped]
    assert listed(account_id=account["id"]) == [mapped]
    assert listed(stage="queued") == [unmapped, mapped]
    assert listed(stage="review") == []


def test_the_list_comes_in_pages(client: TestClient, alice: dict[str, str]) -> None:
    uploaded = [accepted(upload(client, alice)) for _ in range(3)]

    first = client.get(IMPORTS, params={"limit": "2"}, headers=alice).json()
    rest = client.get(
        IMPORTS, params={"limit": "2", "cursor": first["next_cursor"]}, headers=alice
    ).json()

    assert [item["id"] for item in first["items"]] == uploaded[:2]
    assert ([item["id"] for item in rest["items"]], rest["next_cursor"]) == (
        uploaded[2:],
        None,
    )


def pages(client: TestClient, headers: dict[str, str], **query: str) -> list[list[str]]:
    """The IDs on each page of two, from the first page to the last."""
    found: list[list[str]] = []
    cursor: dict[str, str] = {}
    while True:
        response = client.get(
            IMPORTS, params={"limit": "2", **query, **cursor}, headers=headers
        )
        assert response.status_code == 200, response.text
        page = response.json()
        found.append([item["id"] for item in page["items"]])
        if page["next_cursor"] is None:
            return found
        cursor = {"cursor": page["next_cursor"]}


def uploaded_each_minute(
    client: TestClient, clock: FixedClock, headers: dict[str, str], sizes: Sequence[int]
) -> list[str]:
    """That many imports queued at one time, for each of ``sizes`` a minute later."""
    uploaded: list[str] = []
    for size in sizes:
        uploaded += [accepted(upload(client, headers)) for _ in range(size)]
        clock.advance(timedelta(minutes=1))
    return uploaded


def test_newest_first_is_the_exact_reverse_of_the_list(
    client: TestClient, clock: FixedClock, alice: dict[str, str]
) -> None:
    """The first page ends among imports queued at one time, and so does the second."""
    whole = uploaded_each_minute(client, clock, alice, (1, 3, 1))

    assert pages(client, alice) == [whole[:2], whole[2:4], whole[4:]]
    assert pages(client, alice, order="asc") == pages(client, alice)
    newest = whole[::-1]
    assert pages(client, alice, order="desc") == [newest[:2], newest[2:4], newest[4:]]


def test_the_filters_work_newest_first_too(
    client: TestClient, clock: FixedClock, alice: dict[str, str]
) -> None:
    account = client.post(ACCOUNTS, json=WALLET, headers=alice).json()["id"]
    mapped = [
        accepted(upload(client, alice, data=data))
        for data in ({"account_id": account}, None, {"account_id": account})
    ]
    clock.advance(timedelta(minutes=1))
    last = accepted(upload(client, alice, data={"account_id": account}))

    of_account = pages(client, alice, order="desc", account_id=account)
    assert of_account == [[last, mapped[2]], [mapped[0]]]
    queued = pages(client, alice, order="desc", stage="queued")
    assert queued == [[last, mapped[2]], [mapped[1], mapped[0]]]
    assert pages(client, alice, order="desc", stage="review") == [[]]


@pytest.mark.parametrize(
    ("issued", "sent"), [("asc", "desc"), ("desc", "asc"), ("desc", None)]
)
def test_a_cursor_of_the_other_order_is_refused(
    client: TestClient, alice: dict[str, str], issued: str, sent: str | None
) -> None:
    for _ in range(2):
        accepted(upload(client, alice))
    first = client.get(
        IMPORTS, params={"limit": "1", "order": issued}, headers=alice
    ).json()

    response = client.get(
        IMPORTS,
        params={"cursor": first["next_cursor"]}
        | ({} if sent is None else {"order": sent}),
        headers=alice,
    )

    assert error_of(response) == (
        422,
        "validation_error",
        [{"path": "cursor", "reason": "invalid_cursor"}],
    )


def test_any_other_order_is_refused(client: TestClient, alice: dict[str, str]) -> None:
    response = client.get(IMPORTS, params={"order": "newest"}, headers=alice)

    assert error_of(response) == (
        422,
        "validation_error",
        [{"path": "order", "reason": "literal_error"}],
    )


def test_an_import_added_meanwhile_moves_no_other_between_the_newest_pages(
    client: TestClient, clock: FixedClock, alice: dict[str, str]
) -> None:
    uploaded = [accepted(upload(client, alice)) for _ in range(4)]
    newest = {"limit": "2", "order": "desc"}
    first = client.get(IMPORTS, params=newest, headers=alice).json()

    accepted(upload(client, alice))
    clock.advance(timedelta(minutes=1))
    accepted(upload(client, alice))
    rest = client.get(
        IMPORTS, params={**newest, "cursor": first["next_cursor"]}, headers=alice
    ).json()

    assert [item["id"] for item in first["items"] + rest["items"]] == uploaded[::-1]
    assert rest["next_cursor"] is None


@pytest.mark.parametrize(
    "queued_at",
    [
        datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=2))),
        datetime(2026, 12, 1, 9),
    ],
    ids=["not-utc", "naive"],
)
def test_a_cursor_with_a_time_the_api_never_writes_is_invalid(
    client: TestClient, alice: dict[str, str], queued_at: datetime
) -> None:
    """Every cursor the API writes holds a UTC time."""
    any_times = CursorPagination(TypeAdapter(tuple[datetime, UUID]))
    cursor = any_times.encode((queued_at, new_id()))

    response = client.get(IMPORTS, params={"cursor": cursor}, headers=alice)

    assert error_of(response) == (
        422,
        "validation_error",
        [{"path": "cursor", "reason": "invalid_cursor"}],
    )


def test_on_psycopg_in_another_time_zone_times_and_cursors_stay_utc(
    open_client: OpenClient,
    api_settings: ApiSettings,
    alice: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """psycopg reads a time in the session's zone. The API writes UTC."""
    monkeypatch.setenv("PGTZ", "America/New_York")
    database = api_settings.database.model_copy(update={"driver": "psycopg"})
    client = open_client(api_settings.model_copy(update={"database": database}))
    uploaded = [accepted(upload(client, alice, content)) for content in (b"a", b"b")]

    first = client.get(IMPORTS, params={"limit": "1"}, headers=alice).json()
    rest = client.get(
        IMPORTS, params={"limit": "1", "cursor": first["next_cursor"]}, headers=alice
    ).json()

    assert first["items"][0]["queued_at"] == "2026-12-01T09:00:00Z"
    assert [item["id"] for item in first["items"] + rest["items"]] == uploaded


class Spool:
    """Records the temporary files uploads open."""

    def __init__(self) -> None:
        self.files: list[BinaryIO] = []

    def __call__(self) -> BinaryIO:
        file = tempfile.TemporaryFile()  # noqa: SIM115 - the code under test closes it
        self.files.append(file)
        return file


async def test_every_temporary_file_is_deleted_whatever_the_outcome(
    monkeypatch: pytest.MonkeyPatch,
    open_client: OpenClient,
    store_down_settings: ApiSettings,
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
) -> None:
    """A temporary file is unlinked when it is opened, so closing it deletes it."""
    spool = Spool()
    monkeypatch.setattr(uploads, "TemporaryFile", spool)
    alices_account = client.post(ACCOUNTS, json=WALLET, headers=alice).json()

    outcomes = [
        upload(client, alice).status_code,
        upload(client, alice, b"").status_code,
        upload(client, boris, data={"account_id": alices_account["id"]}).status_code,
        upload(open_client(store_down_settings), alice, b"other").status_code,
    ]

    assert outcomes == [202, 422, 404, 503]
    assert [file.closed for file in spool.files] == [True] * 4


def test_while_the_store_is_down_only_uploads_and_downloads_fail(
    open_client: OpenClient,
    client: TestClient,
    store_down_settings: ApiSettings,
    alice: dict[str, str],
) -> None:
    import_id = accepted(upload(client, alice))
    store_down = open_client(store_down_settings)

    responses = {
        "readiness": store_down.get("/health/ready"),
        "list": store_down.get(IMPORTS, headers=alice),
        "import": store_down.get(f"{IMPORTS}/{import_id}", headers=alice),
        "upload": upload(store_down, alice, b"other bytes"),
        "download": store_down.get(f"{IMPORTS}/{import_id}/file", headers=alice),
    }

    assert {name: response.status_code for name, response in responses.items()} == {
        "readiness": 200,
        "list": 200,
        "import": 200,
        "upload": 503,
        "download": 503,
    }
    assert responses["upload"].json()["error"]["reason"] == "object_store_unavailable"
    assert responses["download"].json()["error"]["reason"] == (
        "object_store_unavailable"
    )
