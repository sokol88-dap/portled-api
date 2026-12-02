"""The ``portfolio-ledger`` admin command line."""

import getpass
import hmac
import sys
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, NoReturn, TextIO

import typer

from src import __version__
from src.auth.service import (
    UserAdministrationError,
    create_user,
    disable_user,
    list_users,
    normalize_login,
)
from src.catalog.core.settings import DEFAULT_CURRENCY, OwnerSettings
from src.config import ApiSettings, DatabaseSettings, MigrationSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

# A traceback never shows local variables: one of them can be a password
# (docs/security.md#logging-and-secrets). It is Typer's default, kept explicit.
app = typer.Typer(no_args_is_help=True, pretty_exceptions_show_locals=False)
users_app = typer.Typer(no_args_is_help=True, help="Create, disable and list users.")
app.add_typer(users_app, name="users")


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"portfolio-ledger {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Show the version and exit.",
        ),
    ] = False,
) -> None:
    """Administer the Portfolio Ledger service."""


def _fail(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(1)


@contextmanager
def _unit_of_work(database: DatabaseSettings) -> Generator[UnitOfWork]:
    """Transactions as the role that ``database`` signs in as."""
    engine = create_database_engine(database)
    try:
        yield UnitOfWork(engine)
    finally:
        engine.dispose()


def read_new_password(stdin: TextIO) -> str:
    """Read the new user's password. It never comes from argv.

    At a terminal, ``getpass`` asks for it twice without echo. Otherwise, as under
    ``docker compose exec -T`` or in a script, the password is the first line of
    stdin without its line ending (docs/operations.md#managing-users).
    """
    if not stdin.isatty():
        return stdin.readline().rstrip("\r\n")
    password = getpass.getpass("Password: ")
    repeated = getpass.getpass("Repeat the password: ")
    if not hmac.compare_digest(password.encode(), repeated.encode()):
        _fail("the passwords do not match.")
    return password


@users_app.command("create")
def users_create(
    login: Annotated[
        str, typer.Argument(help="Normalised with NFKC, case folding and trimming.")
    ],
    display_currency: Annotated[
        str, typer.Option(help="ISO 4217 code that values are shown in.")
    ] = DEFAULT_CURRENCY,
    goal_currency: Annotated[
        str, typer.Option(help="ISO 4217 code that goals are set in.")
    ] = DEFAULT_CURRENCY,
    spending_currency: Annotated[
        str | None, typer.Option(help="ISO 4217 code the owner spends in.")
    ] = None,
    spending_country: Annotated[
        str | None, typer.Option(help="ISO 3166-1 alpha-2 code the owner spends in.")
    ] = None,
) -> None:
    """Create a user and its owner settings.

    The password is asked twice with hidden input. When stdin isn't a terminal, it
    is the first line of stdin instead.
    """
    settings = OwnerSettings(
        display_currency=display_currency,
        goal_currency=goal_currency,
        spending_currency=spending_currency,
        spending_country=spending_country,
    )
    try:
        # A bad login fails before the password is asked for.
        login_normalized = normalize_login(login)
        password = read_new_password(sys.stdin)
        with _unit_of_work(ApiSettings().database) as uow:
            create_user(uow, login, password, settings)
    except UserAdministrationError as error:
        _fail(str(error))
    typer.echo(f"Created user {login_normalized}.")


@users_app.command("disable")
def users_disable(login: str) -> None:
    """Disable a user, so that it can no longer sign in."""
    try:
        login_normalized = normalize_login(login)
        with _unit_of_work(ApiSettings().database) as uow:
            disable_user(uow, login)
    except UserAdministrationError as error:
        _fail(str(error))
    typer.echo(f"Disabled user {login_normalized}.")


@users_app.command("list")
def users_list() -> None:
    """List every user, with its status, as tab-separated lines. Times are UTC.

    It runs in the ``migrate`` service: only ``portled_migrator`` may list users.
    """
    try:
        with _unit_of_work(MigrationSettings().database) as uow:
            users = list_users(uow)
    except UserAdministrationError as error:
        _fail(str(error))
    typer.echo("login\tstatus\tcreated_at\tdisabled_at")
    for user in users:
        disabled_at = "" if user.disabled_at is None else _utc(user.disabled_at)
        typer.echo(
            f"{user.login}\t{user.status}\t{_utc(user.created_at)}\t{disabled_at}"
        )


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")
