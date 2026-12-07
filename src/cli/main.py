"""The ``portfolio-ledger`` admin command line."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, NoReturn
from uuid import UUID

import typer

from src import __version__
from src.auth.repository import UserSummary
from src.auth.service import (
    UserAdministrationError,
    disable_user,
    link_identity,
    list_users,
)
from src.config import CliSettings, DatabaseSettings, MigrationSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork

# A traceback never shows local variables: the settings hold the database
# password (docs/security.md#logging-and-secrets). It is Typer's default, kept
# explicit.
app = typer.Typer(no_args_is_help=True, pretty_exceptions_show_locals=False)
users_app = typer.Typer(
    no_args_is_help=True,
    help=(
        "List, disable and link the local users. People and their credentials"
        " are managed in the identity provider (docs/operations.md#managing-users)."
    ),
)
app.add_typer(users_app, name="users")

SUBJECT_HELP = "The identity's subject: its user ID in the identity provider."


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


@asynccontextmanager
async def _unit_of_work(database: DatabaseSettings) -> AsyncGenerator[UnitOfWork]:
    """Transactions as the role that ``database`` signs in as."""
    engine = create_database_engine(database)
    try:
        yield UnitOfWork(engine)
    finally:
        await engine.dispose()


async def _disable(database: DatabaseSettings, issuer: str, subject: str) -> None:
    async with _unit_of_work(database) as uow:
        await disable_user(uow, issuer, subject)


async def _link(
    database: DatabaseSettings, user_id: UUID, issuer: str, subject: str
) -> None:
    async with _unit_of_work(database) as uow:
        await link_identity(uow, user_id, issuer, subject)


async def _list(database: DatabaseSettings) -> list[UserSummary]:
    async with _unit_of_work(database) as uow:
        return await list_users(uow)


@users_app.command("disable")
def users_disable(
    subject: Annotated[str, typer.Argument(help=SUBJECT_HELP)],
) -> None:
    """Disable the user of an identity of the configured issuer. Its next request
    is refused, even with an access token that hasn't expired."""
    settings = CliSettings()
    try:
        asyncio.run(_disable(settings.database, settings.oidc.issuer, subject))
    except UserAdministrationError as error:
        _fail(str(error))
    typer.echo(f"Disabled the user of {subject}.")


@users_app.command("link")
def users_link(
    user_id: Annotated[UUID, typer.Argument(help="The local user's ID.")],
    subject: Annotated[str, typer.Argument(help=SUBJECT_HELP)],
) -> None:
    """Make an identity of the configured issuer sign in as an existing user, such
    as one from before the identity provider, and reach its data."""
    settings = CliSettings()
    try:
        asyncio.run(_link(settings.database, user_id, settings.oidc.issuer, subject))
    except UserAdministrationError as error:
        _fail(str(error))
    typer.echo(f"Linked user {user_id} to {subject}.")


@users_app.command("list")
def users_list() -> None:
    """List every user, with its identity and status, as tab-separated lines.
    Times are UTC.

    It runs in the ``migrate`` service: only ``portled_migrator`` may list users.
    """
    try:
        users = asyncio.run(_list(MigrationSettings().database))
    except UserAdministrationError as error:
        _fail(str(error))
    typer.echo("id\tissuer\tsubject\tlegacy_login\tstatus\tcreated_at\tdisabled_at")
    for user in users:
        fields = [
            str(user.user_id),
            user.identity_issuer or "",
            user.identity_subject or "",
            user.legacy_login or "",
            user.status,
            _utc(user.created_at),
            "" if user.disabled_at is None else _utc(user.disabled_at),
        ]
        typer.echo("\t".join(fields))


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")
