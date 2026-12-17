"""The ``portfolio-ledger`` admin command line."""

import asyncio
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, NoReturn
from uuid import UUID

import typer

from src import __version__
from src.auth.repository import UserSummary
from src.auth.service import (
    ListingNotAllowed,
    UserAdministrationError,
    disable_user,
    link_identity,
    list_users,
)
from src.common.errors import ObjectStoreUnavailable
from src.config import CliSettings, DatabaseSettings, MigrationSettings, StorageSettings
from src.db.engine import create_database_engine
from src.db.uow import UnitOfWork
from src.imports.object_store import S3OriginalStore
from src.imports.storage_maintenance import (
    SweepCounts,
    VerifyCounts,
    grace_cutoff,
    sweep,
    verify,
)

# Never show locals: the settings hold the database password.
app = typer.Typer(no_args_is_help=True, pretty_exceptions_show_locals=False)
users_app = typer.Typer(
    no_args_is_help=True,
    help=(
        "List, disable and link the local users. People and their credentials"
        " are managed in the identity provider (docs/operations.md#managing-users)."
    ),
)
app.add_typer(users_app, name="users")
storage_app = typer.Typer(
    no_args_is_help=True,
    help=(
        "Keep the stored originals and the database in step. Run in the migrate"
        " service (docs/operations.md#storage-commands)."
    ),
)
app.add_typer(storage_app, name="storage")

SUBJECT_HELP = "The identity's subject: its user ID in the identity provider."
_DURATION = re.compile(r"([0-9]+)([smhd])")
_DURATION_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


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


def _grace_period(value: str) -> timedelta:
    match = _DURATION.fullmatch(value)
    if match is None:
        raise typer.BadParameter(
            "give a number and a unit, s, m, h or d, such as 24h.",
            param_hint="--older-than",
        )
    return timedelta(**{_DURATION_UNITS[match[2]]: int(match[1])})


async def _sweep(settings: StorageSettings, older_than: timedelta) -> SweepCounts:
    async with _unit_of_work(settings.database) as uow:
        cutoff = await grace_cutoff(uow, older_than)
        return await sweep(uow, S3OriginalStore(settings.object_store), cutoff)


async def _verify(settings: StorageSettings, deep: bool) -> VerifyCounts:
    async with _unit_of_work(settings.database) as uow:
        return await verify(uow, S3OriginalStore(settings.object_store), deep=deep)


def _storage_failure(error: Exception) -> NoReturn:
    if isinstance(error, ListingNotAllowed):
        _fail(
            "only portled_migrator may run the storage commands. Run them in the"
            " migrate service."
        )
    _fail("the object store can't be reached.")


@storage_app.command("sweep")
def storage_sweep(
    older_than: Annotated[
        str,
        typer.Option(
            "--older-than",
            help="The grace period: a number and a unit, s, m, h or d.",
        ),
    ] = "1h",
) -> None:
    """Delete the pending files untouched for the grace period, then their objects,
    and the objects without a file that are older than it. Prints the counts."""
    grace = _grace_period(older_than)
    try:
        counts = asyncio.run(_sweep(StorageSettings(), grace))
    except (ListingNotAllowed, ObjectStoreUnavailable) as error:
        _storage_failure(error)
    typer.echo(
        f"Removed {counts.pending_files} pending files and"
        f" {counts.objects_without_a_file} objects without a file."
    )


@storage_app.command("verify")
def storage_verify(
    deep: Annotated[
        bool,
        typer.Option("--deep", help="Also read every object and check its SHA-256."),
    ] = False,
) -> None:
    """Mark each stored file whose object is missing or of another size, and fail
    its open imports. Store again each file whose object is back. Prints the
    counts."""
    try:
        counts = asyncio.run(_verify(StorageSettings(), deep))
    except (ListingNotAllowed, ObjectStoreUnavailable) as error:
        _storage_failure(error)
    typer.echo(
        f"Checked {counts.checked} files: {counts.missing} missing,"
        f" {counts.corrupt} corrupt, {counts.restored} stored again."
    )
