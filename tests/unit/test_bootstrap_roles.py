"""deploy/postgres/bootstrap-roles.sql takes role passwords only from psql variables."""

import re
from pathlib import Path

BOOTSTRAP = Path(__file__).parents[2] / "deploy" / "postgres" / "bootstrap-roles.sql"


def test_passwords_come_only_from_psql_variables() -> None:
    statements = re.sub(r"--.*", "", BOOTSTRAP.read_text(encoding="utf-8"))

    passwords = re.findall(r"\bPASSWORD\b\s*([^;\n]*)", statements, re.IGNORECASE)

    assert passwords == [
        ":'migrator_password'",
        ":'api_password'",
        ":'worker_password'",
    ]
