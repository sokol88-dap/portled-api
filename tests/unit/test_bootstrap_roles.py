"""The database bootstraps take role passwords only from psql variables."""

import re
from pathlib import Path

import pytest

POSTGRES = Path(__file__).parents[2] / "deploy" / "postgres"


@pytest.mark.parametrize(
    ("bootstrap", "passwords"),
    [
        (
            "bootstrap-roles.sql",
            [":'migrator_password'", ":'api_password'", ":'worker_password'"],
        ),
        ("bootstrap-keycloak.sql", [":'keycloak_password'"]),
    ],
)
def test_passwords_come_only_from_psql_variables(
    bootstrap: str, passwords: list[str]
) -> None:
    statements = re.sub(r"--.*", "", (POSTGRES / bootstrap).read_text(encoding="utf-8"))

    found = re.findall(r"\bPASSWORD\b\s*([^;\n]*)", statements, re.IGNORECASE)

    assert found == passwords
