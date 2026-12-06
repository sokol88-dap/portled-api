"""Asset identifiers in canonical form (docs/data-model.md#catalog): the form two
identifiers are compared in, so one security has one asset however each broker
writes its identifiers."""

import pytest

from src.catalog.core.identifiers import (
    InvalidIsin,
    SearchForms,
    canonical_contract_address,
    canonical_isin,
    canonical_network,
    canonical_symbol,
    search_forms,
)


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ("XS0000000017", "XS0000000017"),
        ("xs12345678a3", "XS12345678A3"),
        ("US0378331005", "US0378331005"),
    ],
    ids=["digits", "letters-in-lower-case", "letters-in-the-country"],
)
def test_an_isin_is_kept_in_upper_case(sent: str, expected: str) -> None:
    assert canonical_isin(sent) == expected


@pytest.mark.parametrize(
    "isin",
    [
        "XS0000000018",
        "XS000000001",
        "XS00000000177",
        "X10000000017",
        "XS000000001A",
        "XS 000000017",
        "x\u017f0000000017",
    ],
    ids=[
        "wrong-check-digit",
        "too-short",
        "too-long",
        "digit-in-country",
        "letter-as-check-digit",
        "space-inside",
        "letter-that-upper-case-makes-ascii",
    ],
)
def test_an_isin_with_a_wrong_form_or_check_digit_is_refused(isin: str) -> None:
    with pytest.raises(InvalidIsin):
        canonical_isin(isin)


def test_tickers_and_exchanges_are_compared_in_upper_case() -> None:
    assert canonical_symbol("abc.b") == "ABC.B"
    assert canonical_symbol("Exchange e") == "EXCHANGE E"


def test_a_network_is_compared_in_lower_case() -> None:
    assert canonical_network("Ethereum") == "ethereum"


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ("0xAbC123", "0xabc123"),
        ("0XABC123", "0xabc123"),
        ("So1AnaBase58Address", "So1AnaBase58Address"),
        ("0XYZ", "0XYZ"),
    ],
    ids=[
        "hex-ignores-case",
        "upper-case-prefix",
        "other-address-keeps-case",
        "prefix-without-hex",
    ],
)
def test_only_a_hex_contract_address_ignores_case(sent: str, expected: str) -> None:
    assert canonical_contract_address(sent) == expected


@pytest.mark.parametrize(
    ("searched", "expected"),
    [
        ("0XAbC", SearchForms(None, "0XABC", "0xabc", None)),
        (
            "xs0000000017",
            SearchForms("XS0000000017", "XS0000000017", "xs0000000017", None),
        ),
        ("Abcd", SearchForms(None, "ABCD", "Abcd", None)),
        (
            "x\u017f0000000017",
            SearchForms(None, "XS0000000017", "x\u017f0000000017", None),
        ),
        ("gel", SearchForms(None, "GEL", "gel", "GEL")),
        ("u\u017fd", SearchForms(None, "USD", "u\u017fd", None)),
    ],
    ids=[
        "hex-address",
        "isin",
        "case-sensitive-address",
        "isin-with-a-non-ascii-letter",
        "currency",
        "currency-with-a-non-ascii-letter",
    ],
)
def test_a_search_takes_the_form_of_each_kind_of_identifier(
    searched: str, expected: SearchForms
) -> None:
    assert search_forms(searched) == expected
