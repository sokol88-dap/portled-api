"""The Alembic scripts and their reference data ship inside the package."""

import csv
from importlib.resources import files
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

REPO_ROOT = Path(__file__).parents[2]
PACKAGED_MIGRATIONS = files("portfolio_ledger") / "migrations"


def read_packaged_csv(name: str) -> dict[str, dict[str, str]]:
    """Rows keyed by ``code``, after checking that no code repeats."""
    with (PACKAGED_MIGRATIONS / "data" / name).open(encoding="utf-8") as lines:
        rows = list(csv.DictReader(lines))
    by_code = {row["code"]: row for row in rows}
    assert len(by_code) == len(rows), f"{name} repeats a code"
    return by_code


def test_alembic_loads_the_packaged_scripts_with_one_head() -> None:
    scripts = ScriptDirectory.from_config(Config(REPO_ROOT / "alembic.ini"))

    assert Path(scripts.dir) == Path(str(PACKAGED_MIGRATIONS))
    assert len(scripts.get_heads()) == 1


def test_iso_currencies_ship_with_the_package() -> None:
    currencies = read_packaged_csv("iso4217_currencies.csv")

    assert len(currencies) == 178
    assert all(len(code) == 3 and code.isupper() for code in currencies)
    assert currencies["GEL"] == {"code": "GEL", "name": "Lari", "minor_units": "2"}
    assert currencies["JPY"]["minor_units"] == "0"
    assert currencies["XAU"]["minor_units"] == ""


def test_iso_countries_ship_with_the_package() -> None:
    countries = read_packaged_csv("iso3166_1_countries.csv")

    assert len(countries) == 249
    assert all(len(code) == 2 and code.isupper() for code in countries)
    assert countries["GE"]["name"] == "Georgia"
