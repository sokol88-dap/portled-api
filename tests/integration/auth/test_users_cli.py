"""``portfolio-ledger users``: create and disable run as ``portled_api``, list as
``portled_migrator``, against real PostgreSQL (docs/security.md#passwords,
docs/operations.md#managing-users).

The password goes in on stdin, the path a script takes when stdin isn't a
terminal. It never goes in argv.
"""

import secrets
from typing import TYPE_CHECKING

import pytest
from argon2 import PasswordHasher
from sqlalchemy import Row, select
from typer.testing import CliRunner, Result

from src.auth import repository
from src.auth.tables import users
from src.catalog.tables import owner_settings
from src.cli.main import app
from src.common.ids import OwnerId
from src.db.uow import UnitOfWork

if TYPE_CHECKING:
    from conftest import WorkerDatabase

PASSWORD = "correct horse battery staple"


def database_env(worker_database: WorkerDatabase, role: str) -> dict[str, str]:
    """The variables the CLI reads in a container that signs in as ``role``,
    aimed at this worker's database."""
    database = worker_database.settings_for(role)
    return {
        "PORTLED_DATABASE__HOST": database.host,
        "PORTLED_DATABASE__PORT": str(database.port),
        "PORTLED_DATABASE__NAME": database.name,
        "PORTLED_DATABASE__USER": database.user,
        "PORTLED_DATABASE__PASSWORD": database.password.get_secret_value(),
    }


@pytest.fixture
def cli_env(worker_database: WorkerDatabase) -> dict[str, str]:
    """As in the ``api`` container."""
    return database_env(worker_database, "portled_api")


@pytest.fixture
def migrator_env(worker_database: WorkerDatabase) -> dict[str, str]:
    """As in the ``migrate`` container."""
    return database_env(worker_database, "portled_migrator")


@pytest.fixture
def login() -> str:
    return f"alice-{secrets.token_hex(4)}"


def run(env: dict[str, str], *args: str, stdin: str = "") -> Result:
    return CliRunner().invoke(app, ["users", *args], input=stdin, env=env)


def create(env: dict[str, str], login: str, *options: str) -> Result:
    return run(env, "create", login, *options, stdin=f"{PASSWORD}\n")


def owner_of(api_uow: UnitOfWork, login: str) -> OwnerId:
    with api_uow.system_transaction() as session:
        owner = repository.find_user_id(session, login)
    assert owner is not None
    return owner


def stored_user(api_uow: UnitOfWork, login: str) -> Row[tuple[object, ...]]:
    with api_uow.owner_transaction(owner_of(api_uow, login)) as session:
        return session.execute(select(users)).one()


def stored_settings(api_uow: UnitOfWork, login: str) -> tuple[object, ...]:
    with api_uow.owner_transaction(owner_of(api_uow, login)) as session:
        row = session.execute(
            select(
                owner_settings.c.display_currency,
                owner_settings.c.goal_currency,
                owner_settings.c.spending_currency,
                owner_settings.c.spending_country,
            )
        ).one()
    return tuple(row)


# users create


def test_create_reports_the_normalized_login(
    cli_env: dict[str, str], login: str
) -> None:
    result = create(cli_env, f"  {login.upper()} ")

    assert result.exit_code == 0
    assert result.output == f"Created user {login}.\n"


def test_create_stores_the_login_its_normalized_form_and_an_argon2id_hash(
    cli_env: dict[str, str], api_uow: UnitOfWork, login: str
) -> None:
    create(cli_env, login.upper())

    user = stored_user(api_uow, login)
    assert (user.login, user.login_normalized, user.status) == (
        login.upper(),
        login,
        "active",
    )
    assert user.disabled_at is None
    assert user.password_hash.startswith("$argon2id$")
    assert PasswordHasher().verify(user.password_hash, PASSWORD)


def test_create_never_echoes_the_password(cli_env: dict[str, str], login: str) -> None:
    result = create(cli_env, login)

    assert PASSWORD not in result.output


def test_create_gives_the_owner_usd_settings_by_default(
    cli_env: dict[str, str], api_uow: UnitOfWork, login: str
) -> None:
    create(cli_env, login)

    assert stored_settings(api_uow, login) == ("USD", "USD", None, None)


def test_create_stores_the_currencies_and_country_given(
    cli_env: dict[str, str], api_uow: UnitOfWork, login: str
) -> None:
    create(
        cli_env,
        login,
        "--display-currency=EUR",
        "--goal-currency=GEL",
        "--spending-currency=GEL",
        "--spending-country=GE",
    )

    assert stored_settings(api_uow, login) == ("EUR", "GEL", "GEL", "GE")


def test_a_login_that_normalizes_to_a_taken_one_is_rejected_as_a_duplicate(
    cli_env: dict[str, str], api_uow: UnitOfWork, login: str
) -> None:
    create(cli_env, login)
    first = owner_of(api_uow, login)

    result = create(cli_env, login.capitalize())

    assert result.exit_code == 1
    assert result.output == f"Error: the login {login} is taken.\n"
    assert owner_of(api_uow, login) == first


def test_an_invalid_login_is_rejected(cli_env: dict[str, str]) -> None:
    result = create(cli_env, "al")

    assert result.exit_code == 1
    assert result.output == (
        "Error: 'al' is not a valid login. After normalisation a login has 3 to 64"
        " characters from a-z, 0-9, '.', '_' and '-'.\n"
    )


def test_an_empty_password_is_rejected(cli_env: dict[str, str], login: str) -> None:
    result = run(cli_env, "create", login, stdin="\n")

    assert result.exit_code == 1
    assert result.output == "Error: the password must not be empty.\n"


def test_a_password_longer_than_sign_in_takes_is_rejected(
    cli_env: dict[str, str], login: str
) -> None:
    result = run(cli_env, "create", login, stdin=f"{'x' * 1025}\n")

    assert result.exit_code == 1
    assert result.output == (
        "Error: the password must not be longer than 1024 characters.\n"
    )


@pytest.mark.parametrize(
    "options, codes",
    [
        (["--display-currency=usd"], "usd"),
        (["--spending-country=XX"], "XX"),
        (
            ["--goal-currency=ABC", "--spending-currency=GEL", "--spending-country=XX"],
            "ABC, XX",
        ),
        (["--display-currency=GE", "--spending-country=GE"], "GE"),
    ],
    ids=[
        "lowercase-currency",
        "unknown-country",
        "only-the-unknown-ones",
        "country-code-as-currency",
    ],
)
def test_codes_missing_from_the_iso_lists_are_named_and_rejected(
    cli_env: dict[str, str], login: str, options: list[str], codes: str
) -> None:
    result = create(cli_env, login, *options)

    assert result.exit_code == 1
    assert result.output == (
        f"Error: not in the ISO 4217 currency or ISO 3166-1 country list: {codes}.\n"
    )
    assert run(cli_env, "disable", login).exit_code == 1


# users disable


def test_disable_marks_the_user_disabled(
    cli_env: dict[str, str], api_uow: UnitOfWork, login: str
) -> None:
    create(cli_env, login)

    result = run(cli_env, "disable", login.upper())

    assert result.exit_code == 0
    assert result.output == f"Disabled user {login}.\n"
    user = stored_user(api_uow, login)
    assert user.status == "disabled"
    assert user.disabled_at is not None


def test_disabling_a_disabled_user_keeps_the_first_disabled_at(
    cli_env: dict[str, str], api_uow: UnitOfWork, login: str
) -> None:
    create(cli_env, login)
    run(cli_env, "disable", login)
    first = stored_user(api_uow, login).disabled_at

    result = run(cli_env, "disable", login)

    assert result.exit_code == 0
    assert stored_user(api_uow, login).disabled_at == first


def test_disabling_an_unknown_login_fails(cli_env: dict[str, str], login: str) -> None:
    result = run(cli_env, "disable", login)

    assert result.exit_code == 1
    assert result.output == f"Error: no user has the login {login}.\n"


# users list


def test_list_shows_each_user_with_its_status_and_no_password_hash(
    cli_env: dict[str, str], migrator_env: dict[str, str], login: str
) -> None:
    disabled = f"boris-{secrets.token_hex(4)}"
    create(cli_env, login)
    create(cli_env, disabled)
    run(cli_env, "disable", disabled)

    result = run(migrator_env, "list")

    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0] == "login\tstatus\tcreated_at\tdisabled_at"
    rows = {line.split("\t")[0]: line.split("\t")[1:] for line in lines[1:]}
    assert rows[login][0] == "active"
    assert rows[login][2] == ""
    assert rows[disabled][0] == "disabled"
    assert rows[disabled][2] != ""
    assert "$argon2" not in result.output


def test_list_is_refused_to_portled_api(cli_env: dict[str, str]) -> None:
    result = run(cli_env, "list")

    assert result.exit_code == 1
    assert result.output == (
        "Error: only portled_migrator may list users."
        " Run users list in the migrate service.\n"
    )
