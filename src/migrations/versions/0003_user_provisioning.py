"""User provisioning: credentials and status, owner currencies, user lookups.

The change that added revision 0006 edited this revision after it was applied,
because it imported the application's password hashing and login rule, which
revision 0006 removed. The login rule now lives here unchanged, so a database
that has run this revision, or runs it now, is the same. Only the stand-in
password hash differs: every carried-over user now gets ``NO_PASSWORD``, where
each used to get the hash of a random secret of its own. Neither matches any
password, and revision 0006 drops the column.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-02 16:45:03.412034
"""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from alembic import op

from src.catalog.core.settings import DEFAULT_CURRENCY

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The row policy lets portled_api see only its owner's row, so these run as
# portled_auth_lookup (docs/decisions/0015-user-administration-lookups.md).
# The argument is qualified with the function's name: unqualified, the column of
# the same name would shadow it, and the WHERE clause would match every row.
CREATE_AUTH_FIND_LOGIN = """
CREATE FUNCTION portled.auth_find_login(login_normalized text)
  RETURNS TABLE (user_id uuid, password_hash text, status text)
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path = pg_catalog, portled
  AS $$
    SELECT id, password_hash, status
      FROM portled.users
     WHERE users.login_normalized = auth_find_login.login_normalized
  $$
"""

# Everything an administrator needs to see, and never the password hash.
CREATE_AUTH_LIST_USERS = """
CREATE FUNCTION portled.auth_list_users()
  RETURNS TABLE (login text, status text, created_at timestamptz, disabled_at timestamptz)
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path = pg_catalog, portled
  AS $$
    SELECT login, status, created_at, disabled_at
      FROM portled.users
     ORDER BY login_normalized
  $$
"""

# Each function, and the one role that may call it. portled_api can read the
# hash of any login it names, so it must not be able to list the logins.
USER_LOOKUPS = {
    "portled.auth_find_login(text)": (CREATE_AUTH_FIND_LOGIN, "portled_api"),
    "portled.auth_list_users()": (CREATE_AUTH_LIST_USERS, "portled_migrator"),
}


# Revision 0002's tables. Its users and owners are carried over into both.
OWNER_TABLES = ("portled.users", "portled.owner_settings")

# The login rule of this revision, kept here so the revision never changes with
# the application (revision 0006 removed logins from the application).
LOGIN_PATTERN = re.compile(r"[a-z0-9._-]{3,64}")
# What a carried-over user gets in place of a password hash: the Argon2id hash
# of a random secret that was thrown away once it was hashed. No password
# matches it, and the verifier of revisions 0003 to 0005 reads it as a wrong
# password, not as a broken hash. Revision 0006 drops the column, and its
# downgrade writes this again.
NO_PASSWORD = (
    "$argon2id$v=19$m=65536,t=3,p=4$Ecz2ae3o0+slqTKB7rB01Q"
    "$JRduXTQaIch5GhxHy6KQQ0p+sYPNgWpWeGKOoeUtc9o"
)


class InvalidLogin(ValueError):
    pass


def normalize_login(login: str) -> str:
    """NFKC, then case folding, then trimming. Raise ``InvalidLogin`` unless the
    result matches ``LOGIN_PATTERN``."""
    normalized = unicodedata.normalize("NFKC", login).casefold().strip()
    if LOGIN_PATTERN.fullmatch(normalized) is None:
        raise InvalidLogin(login)
    return normalized


def upgrade() -> None:
    add_user_credentials()
    add_owner_currencies()
    carry_over_existing_owners()
    require_user_credentials()
    create_user_lookups()


def downgrade() -> None:
    for signature in USER_LOOKUPS:
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP POLICY auth_lookup ON portled.users")
    # Revoking the table privilege revokes the column privileges with it.
    op.execute("REVOKE SELECT ON portled.users FROM portled_auth_lookup")
    op.execute("REVOKE USAGE ON SCHEMA portled FROM portled_auth_lookup")
    for column in (
        "spending_country",
        "spending_currency",
        "goal_currency",
        "display_currency",
    ):
        op.drop_column("owner_settings", column, schema="portled")
    for column in (
        "disabled_at",
        "created_at",
        "status",
        "password_hash",
        "login_normalized",
    ):
        op.drop_column("users", column, schema="portled")


def add_user_credentials() -> None:
    """The columns ``users create`` and ``users disable`` write
    (docs/data-model.md#authentication). The two without a default stay optional
    until the users that already exist have theirs."""
    for column in (
        sa.Column("login_normalized", sa.Text),
        sa.Column("password_hash", sa.Text),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("disabled_at", sa.TIMESTAMP(timezone=True)),
    ):
        op.add_column("users", column, schema="portled")
    # Unique across every owner: the index sees rows the row policy hides.
    op.create_unique_constraint(None, "users", ["login_normalized"], schema="portled")
    op.create_check_constraint(
        "status", "users", "status IN ('active', 'disabled')", schema="portled"
    )


def add_owner_currencies() -> None:
    """The settings ``users create`` gives a new owner
    (docs/data-model.md#catalog). The owners that already exist get the defaults
    of ``users create``, which the database then forgets."""
    currency = "portled.ref_currencies.code"
    required = ("display_currency", "goal_currency")
    for column in (
        *(
            sa.Column(
                name,
                sa.String(3),
                sa.ForeignKey(currency),
                nullable=False,
                server_default=DEFAULT_CURRENCY,
            )
            for name in required
        ),
        sa.Column("spending_currency", sa.String(3), sa.ForeignKey(currency)),
        sa.Column(
            "spending_country",
            sa.String(2),
            sa.ForeignKey("portled.ref_countries.code"),
        ),
    ):
        op.add_column("owner_settings", column, schema="portled")
    for name in required:
        op.alter_column("owner_settings", name, server_default=None, schema="portled")


def carry_over_existing_owners() -> None:
    """Keep the users and owners that revision 0002 created
    (docs/operations.md#upgrading-an-existing-database).

    A forced row policy hides every row from a transaction without an owner, the
    migrator's too. Unforced, it lets the tables' owner through. The ALTERs lock
    the tables until the transaction ends, so no one else sees them unforced, and
    an error undoes them with the rest of the transaction.
    """
    for table in OWNER_TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    carry_over_existing_users()
    add_missing_owner_settings()
    for table in OWNER_TABLES:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def carry_over_existing_users() -> None:
    """Revision 0002 created users without a password. Each keeps its ID and its
    data, and becomes a disabled user that no password signs in as. Its login loses
    its surrounding whitespace, as ``users create`` stored a login."""
    connection = op.get_bind()
    existing = (
        connection.execute(sa.text("SELECT id, login FROM portled.users"))
        .tuples()
        .all()
    )
    if not existing:
        return
    normalized = normalized_logins(existing)
    connection.execute(
        sa.text(
            "UPDATE portled.users"
            "   SET login = :login, login_normalized = :login_normalized,"
            "       password_hash = :password_hash,"
            "       status = 'disabled', disabled_at = now()"
            " WHERE id = :id"
        ),
        [
            {
                "id": user_id,
                "login": login.strip(),
                "login_normalized": normalized[user_id],
                "password_hash": NO_PASSWORD,
            }
            for user_id, login in existing
        ],
    )


def normalized_logins(existing: Sequence[tuple[UUID, str]]) -> dict[UUID, str]:
    """Each user's normalised login.

    Raise ``RuntimeError`` naming every login that isn't valid or that shares its
    normalised form with another. Which user should keep a login is a person's
    call, so the upgrade stops before it changes anything.
    """
    by_normalized: dict[str, list[tuple[UUID, str]]] = defaultdict(list)
    invalid: list[str] = []
    for user_id, login in existing:
        try:
            by_normalized[normalize_login(login)].append((user_id, login))
        except InvalidLogin:
            invalid.append(login)
    shared = {
        normalized: sorted(login for _, login in users)
        for normalized, users in by_normalized.items()
        if len(users) > 1
    }
    problems = [f"{login!r} is not a valid login" for login in sorted(invalid)] + [
        f"{' and '.join(map(repr, logins))} normalise to {normalized}"
        for normalized, logins in shared.items()
    ]
    if problems:
        raise RuntimeError(
            "Revision 0003 needs every existing user to have a valid login of its"
            " own. Change these as the database superuser, then upgrade again: "
            + "; ".join(problems)
            + "."
        )
    return {users[0][0]: normalized for normalized, users in by_normalized.items()}


def add_missing_owner_settings() -> None:
    """Revision 0002 let a user exist without a settings row. Each such owner gets
    one with the defaults of ``users create``."""
    op.get_bind().execute(
        sa.text(
            "INSERT INTO portled.owner_settings"
            "       (owner_id, display_currency, goal_currency)"
            " SELECT id, :currency, :currency FROM portled.users"
            "  WHERE id NOT IN (SELECT owner_id FROM portled.owner_settings)"
        ),
        {"currency": DEFAULT_CURRENCY},
    )


def require_user_credentials() -> None:
    """Every user has its credentials now, so they become required."""
    for name in ("login_normalized", "password_hash"):
        op.alter_column("users", name, nullable=False, schema="portled")


def create_user_lookups() -> None:
    """The definer functions, hardened as docs/data-model.md#security-definer-functions
    requires: a fixed search_path, EXECUTE for one calling role only, and an owner
    role that can read only the columns they return."""
    op.execute("GRANT USAGE ON SCHEMA portled TO portled_auth_lookup")
    op.execute(
        "GRANT SELECT (id, login, login_normalized, password_hash, status,"
        " created_at, disabled_at) ON portled.users TO portled_auth_lookup"
    )
    op.execute(
        "CREATE POLICY auth_lookup ON portled.users FOR SELECT"
        " TO portled_auth_lookup USING (true)"
    )
    # Giving a function to a role needs that role to have CREATE on the schema.
    # It has it only inside this transaction, so it can never create anything.
    op.execute("GRANT CREATE ON SCHEMA portled TO portled_auth_lookup")
    for signature, (create, _) in USER_LOOKUPS.items():
        op.execute(create)
        op.execute(f"ALTER FUNCTION {signature} OWNER TO portled_auth_lookup")
    op.execute("REVOKE CREATE ON SCHEMA portled FROM portled_auth_lookup")
    # The new owner grants EXECUTE. A grant the migrator gave itself before the
    # hand-over would pass to the new owner along with the function.
    op.execute("SET LOCAL ROLE portled_auth_lookup")
    for signature, (_, caller) in USER_LOOKUPS.items():
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {caller}")
    op.execute("RESET ROLE")
