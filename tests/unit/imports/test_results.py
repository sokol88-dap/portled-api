"""A chunk's results as the contract defines them, what a schema can't check of
them, and the merge of an attempt's chunks into one draft
(docs/import-pipeline.md#extraction-results-and-checkpoints)."""

from typing import Any

import pytest
from pydantic import ValidationError

from src.imports.core.results import (
    ChunkDraft,
    ChunkResult,
    CompleteRequest,
    DraftItem,
    DraftMerge,
    Evidence,
    MergedItem,
    chunk_problems,
    evidence_of,
)
from support.controlled_extractor import CSV_BANK_A, recorded, recorded_chunks

type Json = dict[str, Any]


def chunk(body: Json) -> ChunkResult:
    return ChunkResult.model_validate(body)


def fragment(ref: str) -> Json:
    return {"ref": ref, "kind": "rows", "locator": "rows:1", "text": "x", "ocr": False}


def item(item_no: int, *refs: str) -> Json:
    return {
        "item_no": item_no,
        "kind": "unclassified",
        "reason": "unclear",
        "evidence": [{"fields": ["kind"], "fragment_refs": list(refs), "excerpt": "x"}],
    }


def first_chunk(fragments: list[Json], items: list[Json]) -> ChunkResult:
    return chunk(
        {**recorded(CSV_BANK_A, "chunk-1"), "fragments": fragments, "items": items}
    )


def test_the_csv_recordings_are_valid_results() -> None:
    earlier: set[str] = set()
    problems: list[tuple[str, str]] = []
    for chunk_no, body in enumerate(recorded_chunks(CSV_BANK_A), start=1):
        saved = chunk(body)
        problems += chunk_problems(saved, chunk_no, earlier)
        earlier |= {fragment.ref for fragment in saved.fragments}

    assert problems == []
    assert (
        CompleteRequest.model_validate(recorded(CSV_BANK_A, "complete")).chunk_count
        == 2
    )


def test_a_chunk_saved_under_another_number_is_refused() -> None:
    saved = chunk(recorded(CSV_BANK_A, "chunk-1"))

    assert chunk_problems(saved, 2, set()) == [("chunk_no", "chunk_no_mismatch")]


def test_a_fragment_ref_is_unique_within_the_chunk_and_the_attempt() -> None:
    saved = first_chunk([fragment("a"), fragment("b"), fragment("a")], [item(1, "a")])

    assert chunk_problems(saved, 1, {"b"}) == [
        ("fragments.1.ref", "duplicate_fragment_ref"),
        ("fragments.2.ref", "duplicate_fragment_ref"),
    ]


@pytest.mark.parametrize(
    ("numbers", "problems"),
    [
        ([1, 2, 3], []),
        ([2, 3], [("items.0.item_no", "item_numbers_not_contiguous")]),
        ([1, 3], [("items.1.item_no", "item_numbers_not_contiguous")]),
        ([1, 1, 2], [("items.1.item_no", "duplicate_item_no")]),
        ([2, 1], [("items.0.item_no", "item_numbers_not_contiguous")]),
    ],
    ids=["in-order", "from-two", "a-gap", "repeated", "reversed"],
)
def test_items_are_numbered_from_one_without_gaps(
    numbers: list[int], problems: list[tuple[str, str]]
) -> None:
    saved = first_chunk([fragment("a")], [item(number, "a") for number in numbers])

    assert chunk_problems(saved, 1, set()) == problems


def test_an_item_cites_only_fragments_of_its_chunk_or_earlier_ones() -> None:
    saved = first_chunk([fragment("a")], [item(1, "a", "earlier", "later")])

    assert chunk_problems(saved, 1, {"earlier"}) == [
        ("items.0.evidence.0.fragment_refs.2", "unknown_fragment_ref")
    ]


def draft(body: Json) -> ChunkDraft:
    """What the completion reads back of a saved chunk."""
    return ChunkDraft.model_validate(
        {
            name: body[name]
            for name in ("chunk_no", "carry_out", "sections", "accounts", "items")
        }
    )


def merged(bodies: list[Json]) -> tuple[DraftMerge, list[MergedItem]]:
    merging = DraftMerge()
    items = [entry for body in bodies for entry in merging.add(draft(body))]
    return merging, items


def test_the_merge_numbers_items_across_chunks_in_order() -> None:
    _, items = merged(recorded_chunks(CSV_BANK_A))

    assert [(entry.seq, entry.chunk_no, entry.item.item_no) for entry in items] == [
        (1, 1, 1),
        (2, 1, 2),
        (3, 1, 3),
        (4, 2, 1),
        (5, 2, 2),
        (6, 2, 3),
        (7, 2, 4),
    ]


def test_a_section_keeps_the_latest_values_that_are_not_null() -> None:
    merging, _ = merged(recorded_chunks(CSV_BANK_A))

    (section,) = merging.sections
    assert (
        section.title,
        section.currency,
        section.period_start,
        section.period_end,
    ) == ("Current account 1234", "GEL", "2026-11-01", "2026-11-30")


def test_a_section_and_an_account_merge_across_chunks() -> None:
    first = recorded(CSV_BANK_A, "chunk-1")
    second = recorded(CSV_BANK_A, "chunk-2")
    second["sections"][0]["account_refs"] = ["card-9"]
    second["accounts"] = [{"ref": "acc-1234", "label": None, "number_tail": "9234"}]

    merging, _ = merged([first, second])

    (section,) = merging.sections
    (account,) = merging.accounts
    assert section.account_refs == ["acc-1234", "card-9"]
    assert (account.label, account.number_tail, account.institution_hint) == (
        "Current account 1234",
        "9234",
        "Bank A",
    )


def cited(*cites: tuple[list[str], list[str], str]) -> DraftItem:
    return DraftItem.model_validate(
        {
            "item_no": 1,
            "kind": "operation",
            "evidence": [
                {"fields": fields, "fragment_refs": refs, "excerpt": excerpt}
                for fields, refs, excerpt in cites
            ],
        }
    )


def test_each_cited_fragment_is_one_piece_of_evidence() -> None:
    item = cited(
        (["amount", "currency"], ["a", "b"], "20.00 | GEL"),
        (["currency"], ["a", "a"], "20.00 | GEL"),
    )

    assert evidence_of(item) == (
        Evidence("a", ("amount", "currency"), "20.00 | GEL"),
        Evidence("b", ("amount", "currency"), "20.00 | GEL"),
    )


def test_a_fragment_cited_with_other_excerpts_is_supported_by_its_whole_text() -> None:
    """No field is left with an excerpt that doesn't support it."""
    item = cited(
        (["amount"], ["a", "b"], "20.00"),
        (["booked_on"], ["a"], "31.10.2026"),
    )

    assert evidence_of(item) == (
        Evidence("a", ("amount", "booked_on"), None),
        Evidence("b", ("amount",), "20.00"),
    )


def test_an_unclassified_item_says_why() -> None:
    saved = first_chunk(
        [fragment("a")],
        [
            item(1, "a"),
            {**item(2, "a"), "reason": None},
            {**item(3, "a"), "reason": "  "},
            without_reason(item(4, "a")),
            {**without_reason(item(5, "a")), "kind": "operation"},
        ],
    )

    assert chunk_problems(saved, 1, set()) == [
        ("items.1.reason", "missing"),
        ("items.2.reason", "missing"),
        ("items.3.reason", "missing"),
    ]


def without_reason(body: Json) -> Json:
    return {name: value for name, value in body.items() if name != "reason"}


@pytest.mark.parametrize(
    "path",
    [
        ("fragments", 0, "text"),
        ("items", 0, "evidence", 0, "excerpt"),
        ("accounts", 0, "label"),
        ("carry_out", "column_meanings", 0, "column"),
    ],
    ids=["fragment-text", "excerpt", "account-label", "column"],
)
def test_a_nul_character_is_refused_where_postgresql_cannot_store_it(
    path: tuple[str | int, ...],
) -> None:
    body = recorded(CSV_BANK_A, "chunk-1")
    parent: Any = body
    for step in path[:-1]:
        parent = parent[step]
    parent[path[-1]] = "20.00\x00"

    with pytest.raises(ValidationError) as refused:
        ChunkResult.model_validate(body)

    assert [error["loc"] for error in refused.value.errors()] == [path]


@pytest.mark.parametrize("field", ["page", "row_start", "row_end"])
def test_a_fragment_position_fits_a_postgresql_integer(field: str) -> None:
    body = recorded(CSV_BANK_A, "chunk-1")
    body["fragments"][0][field] = 2_147_483_647
    largest = ChunkResult.model_validate(body)
    body["fragments"][0][field] = 2_147_483_648

    with pytest.raises(ValidationError):
        ChunkResult.model_validate(body)
    assert getattr(largest.fragments[0], field) == 2_147_483_647
