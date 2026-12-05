"""An owner's assets over HTTP: one asset per real security, found by its
identifiers, and kept apart from every other owner's
(docs/api.md#catalog-and-settings)."""

import secrets
import threading
from typing import TYPE_CHECKING

import httpx2
import pytest
from fastapi.testclient import TestClient

from src.common.ids import new_id

if TYPE_CHECKING:
    from conftest import IdentityProvider

ASSETS = "/api/v1/assets"
# Synthetic ISINs with valid check digits.
ISIN = "XS0000000017"
OTHER_ISIN = "XS0000000025"
SHARE = {
    "class": "security",
    "name": "Share S",
    "identifiers": [
        {"scheme": "ticker", "value": "SHS", "exchange": "EXCHANGE E"},
        {"scheme": "isin", "value": ISIN},
    ],
}
RACES = 20
RACERS = 4
TOKEN = {
    "class": "crypto",
    "name": "Token T",
    "identifiers": [{"scheme": "contract", "value": "0xabc123", "network": "ethereum"}],
}


def tickers(count: int) -> list[dict[str, str]]:
    """``count`` distinct tickers on one exchange."""
    return [
        {"scheme": "ticker", "value": f"T{number}", "exchange": "EXCHANGE E"}
        for number in range(count)
    ]


def created(response: httpx2.Response) -> dict[str, object]:
    assert response.status_code == 201, response.text
    body: dict[str, object] = response.json()
    return body


def invalid_fields(response: httpx2.Response) -> tuple[int, list[dict[str, str]]]:
    fields: list[dict[str, str]] = response.json()["error"]["fields"]
    return response.status_code, fields


def conflict(response: httpx2.Response) -> tuple[int, str, object]:
    """The status, the reason and the asset that already has the identifier."""
    error = response.json()["error"]
    return response.status_code, error["reason"], error.get("asset_id")


@pytest.fixture
def alice(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("alice")


@pytest.fixture
def boris(identity_provider: IdentityProvider) -> dict[str, str]:
    return identity_provider.bearer("boris")


@pytest.fixture
def alices_share(client: TestClient, alice: dict[str, str]) -> dict[str, object]:
    return created(client.post(ASSETS, json=SHARE, headers=alice))


def test_alice_gets_one_asset_for_the_same_isin_at_two_brokers(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Broker B's statement writes the ISIN in upper case, Broker C's in lower
    case. Both lead to the one asset."""
    at_broker_b = {
        "class": "security",
        "name": "Share S",
        "identifiers": [{"scheme": "isin", "value": ISIN}],
    }
    asset = created(client.post(ASSETS, json=at_broker_b, headers=alice))
    at_broker_c = {
        "class": "security",
        "name": "S Share, ordinary",
        "identifiers": [{"scheme": "isin", "value": ISIN.lower()}],
    }

    found = client.get(ASSETS, params={"identifier": ISIN.lower()}, headers=alice)
    registered_again = client.post(ASSETS, json=at_broker_c, headers=alice)

    assert found.status_code == 200
    assert [match["id"] for match in found.json()] == [asset["id"]]
    assert conflict(registered_again) == (409, "asset_identifier_exists", asset["id"])
    assert client.get(ASSETS, headers=alice).json() == [asset]


def test_boris_registers_the_same_isin_on_his_own(
    client: TestClient,
    boris: dict[str, str],
    alices_share: dict[str, object],
) -> None:
    boriss_share = created(client.post(ASSETS, json=SHARE, headers=boris))

    assert boriss_share["id"] != alices_share["id"]
    assert boriss_share == {**alices_share, "id": boriss_share["id"]}


@pytest.mark.parametrize(
    "query",
    [
        {},
        {"identifier": ISIN},
        {"identifier": "shs"},
        {"q": "share"},
        {"class": "security"},
    ],
    ids=["all", "isin", "ticker", "name", "class"],
)
def test_searching_as_boris_never_returns_alices_asset(
    client: TestClient,
    alice: dict[str, str],
    boris: dict[str, str],
    alices_share: dict[str, object],
    query: dict[str, str],
) -> None:
    before = client.get(ASSETS, params=query, headers=boris)
    boriss_share = created(client.post(ASSETS, json=SHARE, headers=boris))

    after = client.get(ASSETS, params=query, headers=boris)

    assert before.json() == []
    assert after.json() == [boriss_share]
    assert client.get(ASSETS, params=query, headers=alice).json() == [alices_share]


def test_boris_gets_404_for_alices_asset(
    client: TestClient, boris: dict[str, str], alices_share: dict[str, object]
) -> None:
    response = client.get(f"{ASSETS}/{alices_share['id']}", headers=boris)

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"


def test_an_asset_keeps_its_identifiers_in_canonical_form(
    client: TestClient, alice: dict[str, str]
) -> None:
    body = {
        "class": "security",
        "name": "Share S",
        "identifiers": [
            {"scheme": "isin", "value": f" {ISIN.lower()} "},
            {"scheme": "ticker", "value": "shs", "exchange": "Exchange e"},
        ],
    }

    asset = created(client.post(ASSETS, json=body, headers=alice))

    assert asset == {
        "id": asset["id"],
        "class": "security",
        "name": "Share S",
        "fiat_code": None,
        "identifiers": [
            {"scheme": "isin", "value": ISIN},
            {"scheme": "ticker", "value": "SHS", "exchange": "EXCHANGE E"},
        ],
    }
    assert client.get(f"{ASSETS}/{asset['id']}", headers=alice).json() == asset


def test_a_crypto_token_is_identified_by_its_network_and_contract(
    client: TestClient, alice: dict[str, str]
) -> None:
    body = {
        **TOKEN,
        "identifiers": [
            {"scheme": "contract", "value": "0xABC123", "network": "Ethereum"}
        ],
    }

    asset = created(client.post(ASSETS, json=body, headers=alice))

    assert asset["identifiers"] == TOKEN["identifiers"]
    assert asset["class"] == "crypto"


def test_an_asset_may_have_no_identifiers(
    client: TestClient, alice: dict[str, str]
) -> None:
    body = {"class": "security", "name": "Private fund P"}

    asset = created(client.post(ASSETS, json=body, headers=alice))

    assert asset["identifiers"] == []


def test_an_identifier_sent_twice_is_kept_once(
    client: TestClient, alice: dict[str, str]
) -> None:
    body = {
        **SHARE,
        "identifiers": [
            {"scheme": "isin", "value": ISIN},
            {"scheme": "isin", "value": ISIN.lower()},
        ],
    }

    asset = created(client.post(ASSETS, json=body, headers=alice))

    assert asset["identifiers"] == [{"scheme": "isin", "value": ISIN}]


def test_a_shared_name_never_merges_two_assets(
    client: TestClient, alice: dict[str, str]
) -> None:
    first = created(client.post(ASSETS, json=SHARE, headers=alice))
    same_name = {
        **SHARE,
        "identifiers": [{"scheme": "isin", "value": OTHER_ISIN}],
    }
    no_identifiers = {"class": "security", "name": SHARE["name"]}

    second = created(client.post(ASSETS, json=same_name, headers=alice))
    third = created(client.post(ASSETS, json=no_identifiers, headers=alice))

    assert len({first["id"], second["id"], third["id"]}) == 3
    found = client.get(ASSETS, params={"q": "Share S"}, headers=alice).json()
    assert [asset["id"] for asset in found] == [first["id"], second["id"], third["id"]]


@pytest.mark.parametrize(
    ("first", "again"),
    [
        (
            {"scheme": "ticker", "value": "SHS", "exchange": "EXCHANGE E"},
            {"scheme": "ticker", "value": "shs", "exchange": "exchange e"},
        ),
        (
            {"scheme": "contract", "value": "0xabc123", "network": "ethereum"},
            {"scheme": "contract", "value": "0xABC123", "network": "Ethereum"},
        ),
        (
            {"scheme": "contract", "value": "0xabc123", "network": "ethereum"},
            {"scheme": "contract", "value": "0XABC123", "network": "ethereum"},
        ),
    ],
    ids=["ticker", "contract", "contract-with-upper-case-prefix"],
)
def test_an_identifier_already_registered_gets_409_with_its_asset(
    client: TestClient,
    alice: dict[str, str],
    first: dict[str, str],
    again: dict[str, str],
) -> None:
    body = {"class": "security", "name": "Share S", "identifiers": [first]}
    asset = created(client.post(ASSETS, json=body, headers=alice))
    other = {"class": "crypto", "name": "Other", "identifiers": [again]}

    response = client.post(ASSETS, json=other, headers=alice)

    assert conflict(response) == (409, "asset_identifier_exists", asset["id"])
    assert client.get(ASSETS, headers=alice).json() == [asset]


@pytest.mark.parametrize(
    ("first", "other"),
    [
        (
            {"scheme": "ticker", "value": "SHS", "exchange": "EXCHANGE E"},
            {"scheme": "ticker", "value": "SHS", "exchange": "EXCHANGE F"},
        ),
        (
            {"scheme": "contract", "value": "0xabc123", "network": "ethereum"},
            {"scheme": "contract", "value": "0xabc123", "network": "polygon"},
        ),
        (
            {"scheme": "isin", "value": ISIN},
            {"scheme": "ticker", "value": ISIN, "exchange": "EXCHANGE E"},
        ),
    ],
    ids=["ticker-on-another-exchange", "contract-on-another-network", "other-scheme"],
)
def test_the_same_value_in_another_context_is_another_identifier(
    client: TestClient,
    alice: dict[str, str],
    first: dict[str, str],
    other: dict[str, str],
) -> None:
    body = {"class": "security", "name": "First", "identifiers": [first]}
    registered = created(client.post(ASSETS, json=body, headers=alice))

    response = client.post(
        ASSETS, json={**body, "name": "Other", "identifiers": [other]}, headers=alice
    )

    assert response.status_code == 201
    assert response.json()["id"] != registered["id"]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({}, ["Share S", "Token T", "Bond B"]),
        ({"class": "crypto"}, ["Token T"]),
        ({"q": "s"}, ["Share S"]),
        ({"q": "TOKEN"}, ["Token T"]),
        ({"q": "%"}, []),
        ({"identifier": "0xABC123"}, ["Token T"]),
        ({"identifier": "0XABC123"}, ["Token T"]),
        ({"identifier": "SHS"}, ["Share S"]),
        ({"identifier": OTHER_ISIN.lower()}, ["Bond B"]),
        ({"identifier": "x\u017f0000000017"}, []),
        ({"identifier": "EXCHANGE E"}, []),
        ({"class": "security", "q": "b"}, ["Bond B"]),
        ({"class": "crypto", "identifier": ISIN}, []),
    ],
    ids=[
        "all",
        "class",
        "name",
        "name-in-another-case",
        "name-with-a-wildcard",
        "contract",
        "contract-in-upper-case",
        "ticker",
        "isin",
        "isin-with-a-non-ascii-letter",
        "exchange-is-no-identifier",
        "class-and-name",
        "class-and-identifier",
    ],
)
def test_the_list_searches_by_class_name_and_identifier(
    client: TestClient,
    alice: dict[str, str],
    query: dict[str, str],
    expected: list[str],
) -> None:
    bond = {
        "class": "security",
        "name": "Bond B",
        "identifiers": [{"scheme": "isin", "value": OTHER_ISIN}],
    }
    for body in (SHARE, TOKEN, bond):
        created(client.post(ASSETS, json=body, headers=alice))

    response = client.get(ASSETS, params=query, headers=alice)

    assert response.status_code == 200
    assert [asset["name"] for asset in response.json()] == expected


def test_a_search_compares_a_case_sensitive_address_in_its_own_case(
    client: TestClient, alice: dict[str, str]
) -> None:
    """A base58 address keeps its case, so ``Abcd`` and ``ABCD`` are two tokens,
    though a ticker search for either would find ``ABCD``."""
    tokens = {
        address: created(
            client.post(
                ASSETS,
                json={
                    "class": "crypto",
                    "name": f"Token {address}",
                    "identifiers": [
                        {"scheme": "contract", "value": address, "network": "chain c"}
                    ],
                },
                headers=alice,
            )
        )
        for address in ("Abcd", "ABCD")
    }

    for address, token in tokens.items():
        found = client.get(ASSETS, params={"identifier": address}, headers=alice)
        assert found.json() == [token], address


def test_identifiers_as_long_as_allowed_are_registered(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Every part of an identifier at its longest, in characters of four bytes
    that don't compress, still fits the unique index."""
    longest = [
        "".join(chr(0x10000 + secrets.randbelow(0x10000)) for _ in range(128))
        for _ in range(2)
    ]
    body = {
        "class": "crypto",
        "name": "Token L",
        "identifiers": [
            {"scheme": "contract", "value": longest[0], "network": longest[1]}
        ],
    }

    response = client.post(ASSETS, json=body, headers=alice)

    assert response.status_code == 201, response.text


def test_a_ticker_as_long_as_allowed_once_in_upper_case_is_registered(
    client: TestClient, alice: dict[str, str]
) -> None:
    """Upper case makes each sharp s two letters, so 64 of them are the longest
    such ticker."""
    ticker = {"scheme": "ticker", "value": "\u00df" * 64, "exchange": "E"}
    body = {"class": "security", "name": "Share L", "identifiers": [ticker]}

    asset = created(client.post(ASSETS, json=body, headers=alice))

    assert asset["identifiers"] == [{**ticker, "value": "S" * 128}]
    assert client.get(f"{ASSETS}/{asset['id']}", headers=alice).json() == asset


def test_as_many_identifiers_as_allowed_are_registered(
    client: TestClient, alice: dict[str, str]
) -> None:
    body = {"class": "security", "name": "Share M", "identifiers": tickers(100)}

    asset = created(client.post(ASSETS, json=body, headers=alice))

    assert asset["identifiers"] == sorted(tickers(100), key=lambda sent: sent["value"])


def test_a_change_renames_the_asset_under_the_same_id(
    client: TestClient, alice: dict[str, str], alices_share: dict[str, object]
) -> None:
    response = client.patch(
        f"{ASSETS}/{alices_share['id']}",
        json={"name": "Share S, ordinary"},
        headers=alice,
    )

    assert response.status_code == 200
    assert response.json() == {**alices_share, "name": "Share S, ordinary"}
    assert client.get(ASSETS, headers=alice).json() == [response.json()]


def test_a_change_replaces_the_identifiers(
    client: TestClient, alice: dict[str, str], alices_share: dict[str, object]
) -> None:
    identifiers = [
        {"scheme": "isin", "value": OTHER_ISIN},
        {"scheme": "ticker", "value": "SHS", "exchange": "EXCHANGE E"},
    ]

    response = client.patch(
        f"{ASSETS}/{alices_share['id']}",
        json={"identifiers": identifiers},
        headers=alice,
    )

    assert response.status_code == 200
    assert response.json() == {**alices_share, "identifiers": identifiers}
    found = client.get(ASSETS, params={"identifier": ISIN}, headers=alice)
    assert found.json() == []


def test_a_change_to_another_assets_identifier_gets_409_and_changes_nothing(
    client: TestClient, alice: dict[str, str], alices_share: dict[str, object]
) -> None:
    token = created(client.post(ASSETS, json=TOKEN, headers=alice))
    taken = [{"scheme": "isin", "value": ISIN}]

    response = client.patch(
        f"{ASSETS}/{token['id']}",
        json={"name": "Renamed", "identifiers": taken},
        headers=alice,
    )

    assert conflict(response) == (409, "asset_identifier_exists", alices_share["id"])
    assert client.get(f"{ASSETS}/{token['id']}", headers=alice).json() == token


def test_an_empty_change_returns_the_asset_unchanged(
    client: TestClient, alice: dict[str, str], alices_share: dict[str, object]
) -> None:
    response = client.patch(f"{ASSETS}/{alices_share['id']}", json={}, headers=alice)

    assert response.status_code == 200
    assert response.json() == alices_share


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"name": None}, {"path": "name", "reason": "string_type"}),
        ({"identifiers": None}, {"path": "identifiers", "reason": "list_type"}),
        ({"class": "crypto"}, {"path": "class", "reason": "extra_forbidden"}),
        (
            {"identifiers": [{"scheme": "isin", "value": "XS0000000018"}]},
            {"path": "identifiers.0.isin.value", "reason": "invalid_isin"},
        ),
    ],
    ids=["clear-name", "clear-identifiers", "change-class", "invalid-isin"],
)
def test_an_invalid_change_is_refused(
    client: TestClient,
    alice: dict[str, str],
    alices_share: dict[str, object],
    change: dict[str, object],
    field: dict[str, str],
) -> None:
    response = client.patch(
        f"{ASSETS}/{alices_share['id']}", json=change, headers=alice
    )

    assert invalid_fields(response) == (422, [field])
    assert client.get(f"{ASSETS}/{alices_share['id']}", headers=alice).json() == (
        alices_share
    )


@pytest.mark.parametrize(
    ("body", "fields"),
    [
        (
            {**SHARE, "class": "fiat"},
            [{"path": "class", "reason": "literal_error"}],
        ),
        (
            {**SHARE, "name": ""},
            [{"path": "name", "reason": "string_too_short"}],
        ),
        (
            {**SHARE, "name": "Share\u0000S"},
            [{"path": "name", "reason": "string_pattern_mismatch"}],
        ),
        (
            {"name": "Share S"},
            [{"path": "class", "reason": "missing"}],
        ),
        (
            {**SHARE, "identifiers": [{"scheme": "cusip", "value": "X"}]},
            [{"path": "identifiers.0", "reason": "union_tag_invalid"}],
        ),
        (
            {**SHARE, "identifiers": [{"scheme": "ticker", "value": "SHS"}]},
            [{"path": "identifiers.0.ticker.exchange", "reason": "missing"}],
        ),
        (
            {
                **SHARE,
                "identifiers": [{"scheme": "isin", "value": ISIN, "network": "x"}],
            },
            [{"path": "identifiers.0.isin.network", "reason": "extra_forbidden"}],
        ),
        (
            {**SHARE, "identifiers": [{"scheme": "isin", "value": "  "}]},
            [{"path": "identifiers.0.isin.value", "reason": "string_too_short"}],
        ),
        (
            {
                **SHARE,
                "identifiers": [
                    {"scheme": "ticker", "value": "S" * 129, "exchange": "E" * 128}
                ],
            },
            [{"path": "identifiers.0.ticker.value", "reason": "too_long"}],
        ),
        (
            {
                **SHARE,
                "identifiers": [
                    {"scheme": "ticker", "value": "\u00df" * 65, "exchange": "E"}
                ],
            },
            [{"path": "identifiers.0.ticker.value", "reason": "too_long"}],
        ),
        (
            {
                **SHARE,
                "identifiers": [
                    {"scheme": "contract", "value": "0xab", "network": "\u0130" * 65}
                ],
            },
            [{"path": "identifiers.0.contract.network", "reason": "too_long"}],
        ),
        (
            {**SHARE, "identifiers": tickers(101)},
            [{"path": "identifiers", "reason": "too_long"}],
        ),
        (
            {
                **SHARE,
                "identifiers": [
                    {
                        "scheme": "ticker",
                        "value": "SHS",
                        "exchange": "EXCHANGE E",
                        "owner_id": str(new_id()),
                    }
                ],
            },
            [{"path": "identifiers.0.owner_id", "reason": "owner_override_forbidden"}],
        ),
        (
            {
                **SHARE,
                "identifiers": [
                    {
                        "scheme": "ticker",
                        "value": "SHS",
                        "exchange": "EXCHANGE E",
                        "ticker": "x",
                        "owner_id": str(new_id()),
                    }
                ],
            },
            [
                {"path": "identifiers.0.ticker.ticker", "reason": "extra_forbidden"},
                {
                    "path": "identifiers.0.owner_id",
                    "reason": "owner_override_forbidden",
                },
            ],
        ),
        (
            {
                **SHARE,
                "identifiers": [
                    {"scheme": "isin", "value": ISIN},
                    {"scheme": "isin", "value": "XS0000000018"},
                    {"scheme": "isin", "value": "not an isin"},
                ],
            },
            [
                {"path": "identifiers.1.isin.value", "reason": "invalid_isin"},
                {"path": "identifiers.2.isin.value", "reason": "invalid_isin"},
            ],
        ),
    ],
    ids=[
        "fiat",
        "empty-name",
        "nul-in-name",
        "no-class",
        "unknown-scheme",
        "ticker-without-exchange",
        "isin-with-a-network",
        "blank-value",
        "value-too-long",
        "upper-case-makes-a-ticker-too-long",
        "lower-case-makes-a-network-too-long",
        "too-many-identifiers",
        "owner-id-in-an-identifier",
        "owner-id-beside-a-key-named-as-the-variant",
        "invalid-isins",
    ],
)
def test_an_invalid_asset_is_refused(
    client: TestClient,
    alice: dict[str, str],
    body: dict[str, object],
    fields: list[dict[str, str]],
) -> None:
    response = client.post(ASSETS, json=body, headers=alice)

    assert invalid_fields(response) == (422, fields)
    assert client.get(ASSETS, headers=alice).json() == []


@pytest.mark.parametrize(
    ("query", "field"),
    [
        ({"klass": "security"}, {"path": "klass", "reason": "extra_forbidden"}),
        ({"class": "bond"}, {"path": "class", "reason": "literal_error"}),
        ({"q": "a\u0000b"}, {"path": "q", "reason": "string_pattern_mismatch"}),
        (
            {"identifier": "a\u0000b"},
            {"path": "identifier", "reason": "string_pattern_mismatch"},
        ),
    ],
    ids=["unknown-filter", "unknown-class", "nul-in-name", "nul-in-identifier"],
)
def test_an_invalid_search_is_refused(
    client: TestClient,
    alice: dict[str, str],
    query: dict[str, str],
    field: dict[str, str],
) -> None:
    response = client.get(ASSETS, params=query, headers=alice)

    assert invalid_fields(response) == (422, [field])


@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_an_asset_that_does_not_exist_gets_404(
    client: TestClient, alice: dict[str, str], method: str
) -> None:
    response = client.request(method, f"{ASSETS}/{new_id()}", json={}, headers=alice)

    assert response.status_code == 404
    assert response.json()["error"]["reason"] == "not_found"


def register_at_once(
    live_server: str, headers: dict[str, str]
) -> list[tuple[int, str | None]]:
    """The status and the asset ID of ``RACERS`` registrations of ``SHARE``, sent
    at once. A 409 names the asset that has the identifier."""
    barrier = threading.Barrier(RACERS)
    answers: list[tuple[int, str | None]] = []

    def register() -> None:
        barrier.wait()
        response = httpx2.post(f"{live_server}{ASSETS}", json=SHARE, headers=headers)
        body = response.json()
        asset_id = (
            body["id"] if response.status_code == 201 else body["error"].get("asset_id")
        )
        answers.append((response.status_code, asset_id))

    threads = [threading.Thread(target=register) for _ in range(RACERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return answers


def test_concurrent_registrations_of_one_identifier_make_one_asset(
    live_server: str, identity_provider: IdentityProvider
) -> None:
    for attempt in range(RACES):
        headers = identity_provider.bearer(f"racer-{attempt}")
        # The user exists before the race, which is about the asset alone.
        httpx2.get(f"{live_server}/api/v1/auth/me", headers=headers)

        answers = register_at_once(live_server, headers)

        found = httpx2.get(f"{live_server}{ASSETS}", headers=headers).json()
        assert sorted(status for status, _ in answers) == [201] + [409] * (
            RACERS - 1
        ), f"race {attempt}"
        assert {asset_id for _, asset_id in answers} == {found[0]["id"]}
        assert len(found) == 1, f"race {attempt}"
