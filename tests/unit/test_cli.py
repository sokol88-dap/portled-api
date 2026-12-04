"""The ``portfolio-ledger`` command line and the console scripts."""

import os
import subprocess
import sys
from importlib.metadata import distribution

import pytest
from typer.testing import CliRunner

from src.cli.main import app


def test_version_prints_the_installed_version() -> None:
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert (
        result.output
        == f"portfolio-ledger {distribution('portfolio-ledger').version}\n"
    )


def test_console_scripts_load() -> None:
    scripts = {
        entry_point.name: entry_point
        for entry_point in distribution("portfolio-ledger").entry_points
        if entry_point.group == "console_scripts"
    }

    assert sorted(scripts) == ["document-import-worker", "portfolio-ledger"]
    for script in scripts.values():
        assert callable(script.load())


@pytest.mark.parametrize(
    "args",
    [
        ["users", "disable"],
        ["users", "disable", "alice", "--colour=red"],
        ["users", "link", "not-a-uuid", "alice"],
        ["users", "create", "alice"],
    ],
    ids=["missing-subject", "unknown-option", "invalid-user-id", "removed-command"],
)
def test_a_usage_error_exits_with_status_2(args: list[str]) -> None:
    """Scripts tell a mistyped command from a refused one by the status
    (docs/operations.md#managing-users). Users are created in the identity
    provider, so ``users create`` is no command."""
    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2


def test_a_failed_command_never_prints_the_database_password() -> None:
    password = "unguessable-7f3a9c"
    unreachable_database = {
        "PORTLED_DATABASE__HOST": "127.0.0.1",
        "PORTLED_DATABASE__PORT": "1",
        "PORTLED_DATABASE__USER": "portled_api",
        "PORTLED_DATABASE__PASSWORD": password,
        "PORTLED_OIDC__ISSUER": "https://identity.example/realms/portled",
    }

    # A real process, so that an uncaught error goes through Typer's own
    # exception printing, as it does for an administrator.
    result = subprocess.run(
        [sys.executable, "-c", "from src.cli.main import app; app()"]
        + ["users", "disable", "alice-subject"],
        capture_output=True,
        text=True,
        env={**os.environ, **unreachable_database},
        check=False,
    )

    assert result.returncode == 1
    assert "OperationalError" in result.stderr
    assert password not in result.stdout + result.stderr
