"""The ISO 4217 codes the import checks accept
(docs/import-pipeline.md#validation-checks)."""

import csv
from pathlib import Path

from src.imports.core.currencies import ISO_4217

CURRENCIES = (
    Path(__file__).parents[3] / "src" / "migrations" / "data" / "iso4217_currencies.csv"
)


def test_the_codes_are_the_repositorys_iso_4217_currencies() -> None:
    with CURRENCIES.open(encoding="utf-8") as rows:
        codes = {row["code"] for row in csv.DictReader(rows)}

    assert codes == ISO_4217
