"""The ``portfolio-ledger`` command line and the console scripts."""

import getpass
import io
import os
import subprocess
import sys
from importlib.metadata import distribution

import pytest
import typer
from typer.testing import CliRunner

from src.cli.main import app, read_new_password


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
    [["users", "create"], ["users", "create", "alice", "--colour=red"]],
    ids=["missing-login", "unknown-option"],
)
def test_a_usage_error_exits_with_status_2(args: list[str]) -> None:
    """Scripts tell a mistyped command from a refused one by the status
    (docs/operations.md#managing-users)."""
    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2


# The new user's password (docs/operations.md#managing-users)


class Terminal(io.StringIO):
    """Standard input attached to a terminal."""

    def isatty(self) -> bool:
        return True


def test_at_a_terminal_the_password_is_asked_twice_without_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []

    def hidden_input(prompt: str = "Password: ") -> str:
        prompts.append(prompt)
        return "s3cret"

    monkeypatch.setattr(getpass, "getpass", hidden_input)

    password = read_new_password(Terminal())

    assert password == "s3cret"
    assert prompts == ["Password: ", "Repeat the password: "]


def test_at_a_terminal_two_different_passwords_are_rejected(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = iter(["s3cret", "s3cert"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))

    with pytest.raises(typer.Exit) as exit_info:
        read_new_password(Terminal())

    assert exit_info.value.exit_code == 1
    assert capsys.readouterr().err == "Error: the passwords do not match.\n"


@pytest.mark.parametrize(
    "stdin, password",
    [
        ("s3cret\n", "s3cret"),
        ("s3cret\r\n", "s3cret"),
        ("s3cret", "s3cret"),
        (" s3 cret \nsecond line\n", " s3 cret "),
    ],
    ids=["newline", "crlf", "no-newline", "spaces-kept-later-lines-ignored"],
)
def test_without_a_terminal_the_password_is_the_first_line_of_stdin(
    stdin: str, password: str
) -> None:
    assert read_new_password(io.StringIO(stdin)) == password


def test_a_failed_create_never_prints_the_password() -> None:
    password = "unguessable-7f3a9c"
    unreachable_database = {
        "PORTLED_DATABASE__HOST": "127.0.0.1",
        "PORTLED_DATABASE__PORT": "1",
        "PORTLED_DATABASE__USER": "portled_api",
        "PORTLED_DATABASE__PASSWORD": "unused",
    }

    # A real process, so that an uncaught error goes through Typer's own
    # exception printing, as it does for an administrator.
    result = subprocess.run(
        [sys.executable, "-c", "from src.cli.main import app; app()"]
        + ["users", "create", "alice"],
        input=f"{password}\n",
        capture_output=True,
        text=True,
        env={**os.environ, **unreachable_database},
        check=False,
    )

    assert result.returncode == 1
    assert "OperationalError" in result.stderr
    assert password not in result.stdout + result.stderr
