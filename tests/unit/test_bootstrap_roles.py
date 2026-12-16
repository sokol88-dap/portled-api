"""The database bootstraps: where the passwords come from, and the retired worker role."""

import re
from pathlib import Path

import pytest

POSTGRES = Path(__file__).parents[2] / "deploy" / "postgres"


def statements_of(bootstrap: str) -> str:
    """Without comments, so a comment can't pass for a statement."""
    return re.sub(r"--.*", "", (POSTGRES / bootstrap).read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("bootstrap", "passwords"),
    [
        # The retired worker role's password is removed, never set.
        ("bootstrap-roles.sql", [":'migrator_password'", ":'api_password'", "NULL"]),
        ("bootstrap-keycloak.sql", [":'keycloak_password'"]),
    ],
)
def test_passwords_come_only_from_psql_variables(
    bootstrap: str, passwords: list[str]
) -> None:
    statements = statements_of(bootstrap)

    found = re.findall(r"\bPASSWORD\b\s*([^;\n]*)", statements, re.IGNORECASE)

    assert found == passwords


def test_the_roles_bootstrap_takes_only_the_migrator_and_api_passwords() -> None:
    variables = set(re.findall(r":'(\w+)'", statements_of("bootstrap-roles.sql")))

    assert variables == {"migrator_password", "api_password"}


def test_the_roles_bootstrap_retires_the_worker_role() -> None:
    """A new cluster creates it without a login. Every run takes the login, the
    password and the connection away, so an existing cluster loses them too."""
    statements = " ".join(statements_of("bootstrap-roles.sql").split())

    assert "('portled_worker', 'NOLOGIN')" in statements
    assert "ALTER ROLE portled_worker NOLOGIN PASSWORD NULL;" in statements
    assert "REVOKE CONNECT ON DATABASE portled FROM portled_worker;" in statements
    assert "GRANT CONNECT ON DATABASE portled TO portled_api;" in statements
