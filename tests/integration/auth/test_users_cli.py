"""``portfolio-ledger users``: disable and link run as ``portled_api``, list as
``portled_migrator``, against real PostgreSQL (docs/operations.md#managing-users).

People and their credentials live in the identity provider. These commands act
on the local users that identities sign in as.
"""

from datetime import datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from typer.testing import CliRunner, Result

from src.auth.identity import AuthenticatedIdentity
from src.auth.service import AccountDisabled, user_for
from src.auth.tables import users
from src.cli.main import app
from src.common.ids import OwnerId, new_id
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

ISSUER = "https://identity.example/realms/portled"
ROLES = frozenset({"portled-user"})


def cli_env(worker_database: WorkerDatabase, role: str) -> dict[str, str]:
    """The variables the CLI reads in a container that signs in as ``role``,
    aimed at this worker's database and the provider at ``ISSUER``."""
    database = worker_database.settings_for(role)
    return {
        "PORTLED_DATABASE__HOST": database.host,
        "PORTLED_DATABASE__PORT": str(database.port),
        "PORTLED_DATABASE__NAME": database.name,
        "PORTLED_DATABASE__USER": database.user,
        "PORTLED_DATABASE__PASSWORD": database.password.get_secret_value(),
        "PORTLED_OIDC__ISSUER": ISSUER,
    }


@pytest.fixture
def api_env(worker_database: WorkerDatabase) -> dict[str, str]:
    """As in the ``api`` container."""
    return cli_env(worker_database, "portled_api")


@pytest.fixture
def migrator_env(worker_database: WorkerDatabase) -> dict[str, str]:
    """As in the ``migrate`` container."""
    return cli_env(worker_database, "portled_migrator")


def run(env: dict[str, str], *args: str) -> Result:
    return CliRunner().invoke(app, ["users", *args], env=env)


def identity(subject: str, issuer: str = ISSUER) -> AuthenticatedIdentity:
    return AuthenticatedIdentity(issuer, subject, ROLES, "portled-swagger")


def new_subject() -> str:
    return f"subject-{new_id()}"


def disabled_at(uow: UnitOfWork, owner: OwnerId) -> datetime | None:
    with uow.owner_transaction(owner) as session:
        moment: datetime | None = session.scalar(select(users.c.disabled_at))
    return moment


def test_list_shows_each_user_with_its_identity_and_status(
    migrator_env: dict[str, str], api_uow: UnitOfWork
) -> None:
    subject = new_subject()
    owner = user_for(api_uow, identity(subject))

    result = run(migrator_env, "list")

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == (
        "id\tissuer\tsubject\tlegacy_login\tstatus\tcreated_at\tdisabled_at"
    )
    [line] = [line for line in lines if line.startswith(str(owner))]
    fields = line.split("\t")
    assert fields[:5] == [str(owner), ISSUER, subject, "", "active"]
    assert fields[5].endswith("+00:00")
    assert fields[6] == ""


def test_list_refuses_to_run_as_the_api_role(api_env: dict[str, str]) -> None:
    result = run(api_env, "list")

    assert result.exit_code == 1
    assert "only portled_migrator may list users" in result.output


def test_disable_ends_the_users_access_at_its_next_request(
    api_env: dict[str, str], api_uow: UnitOfWork
) -> None:
    subject = new_subject()
    user_for(api_uow, identity(subject))

    result = run(api_env, "disable", subject)

    assert result.exit_code == 0, result.output
    assert result.output == f"Disabled the user of {subject}.\n"
    with pytest.raises(AccountDisabled):
        user_for(api_uow, identity(subject))


def test_disabling_twice_keeps_the_first_time(
    api_env: dict[str, str], api_uow: UnitOfWork
) -> None:
    subject = new_subject()
    owner = user_for(api_uow, identity(subject))
    run(api_env, "disable", subject)
    first = disabled_at(api_uow, owner)

    again = run(api_env, "disable", subject)

    assert again.exit_code == 0
    assert first is not None
    assert disabled_at(api_uow, owner) == first


def test_disable_names_only_identities_of_the_configured_issuer(
    api_env: dict[str, str], api_uow: UnitOfWork
) -> None:
    subject = new_subject()
    user_for(api_uow, identity(subject))
    elsewhere = user_for(api_uow, identity(subject, issuer=f"{ISSUER}-b"))

    run(api_env, "disable", subject)

    assert disabled_at(api_uow, elsewhere) is None


def test_disable_of_an_unknown_identity_fails(api_env: dict[str, str]) -> None:
    subject = new_subject()

    result = run(api_env, "disable", subject)

    assert result.exit_code == 1
    assert f"Error: no user has the identity {subject}." in result.output


def test_link_makes_another_identity_sign_in_as_an_existing_user(
    api_env: dict[str, str], api_uow: UnitOfWork
) -> None:
    """As when an identity was deleted from the provider and made again, and
    its owner's data must stay theirs (docs/operations.md#linking-an-identity)."""
    old_subject, new = new_subject(), new_subject()
    owner = user_for(api_uow, identity(old_subject))

    result = run(api_env, "link", str(owner), new)

    assert result.exit_code == 0, result.output
    assert result.output == f"Linked user {owner} to {new}.\n"
    assert user_for(api_uow, identity(new)) == owner
    # The old identity no longer reaches the data: it would get a user of its own.
    assert user_for(api_uow, identity(old_subject)) != owner


def test_link_to_an_identity_that_another_user_has_fails(
    api_env: dict[str, str], api_uow: UnitOfWork
) -> None:
    taken = new_subject()
    user_for(api_uow, identity(taken))
    other = user_for(api_uow, identity(new_subject()))

    result = run(api_env, "link", str(other), taken)

    assert result.exit_code == 1
    assert f"Error: the identity {taken} belongs to another user." in result.output


def test_link_of_an_unknown_user_fails(api_env: dict[str, str]) -> None:
    unknown = new_id()

    result = run(api_env, "link", str(unknown), new_subject())

    assert result.exit_code == 1
    assert f"Error: no user has the ID {unknown}." in result.output


@pytest.mark.parametrize(
    "subject", ["", "x" * 256, "alice\nboris"], ids=["empty", "too-long", "line-break"]
)
def test_link_to_a_subject_no_token_could_carry_fails_and_keeps_the_identity(
    api_env: dict[str, str], api_uow: UnitOfWork, subject: str
) -> None:
    """As when a shell variable holding the subject is empty."""
    kept = new_subject()
    owner = user_for(api_uow, identity(kept))

    result = run(api_env, "link", str(owner), subject)

    assert result.exit_code == 1
    assert "is not a valid subject" in result.output
    assert user_for(api_uow, identity(kept)) == owner
