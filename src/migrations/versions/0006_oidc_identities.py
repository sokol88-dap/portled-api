"""Identities from the OpenID Connect provider replace logins, passwords, sessions
and personal tokens (docs/decisions/0017-keycloak-oidc-local-authorization.md).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-04 10:00:00.000000
"""

import importlib
from collections.abc import Sequence
from types import ModuleType

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# An access token names its identity by (iss, sub). The API looks the user up
# before any owner context exists, so this runs as portled_auth_lookup
# (docs/data-model.md#security-definer-functions). The arguments are qualified
# with the function's name, as in revision 0003.
CREATE_AUTH_FIND_IDENTITY = """
CREATE FUNCTION portled.auth_find_identity(issuer text, subject text)
  RETURNS TABLE (user_id uuid, status text)
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path = pg_catalog, portled
  AS $$
    SELECT id, status
      FROM portled.users
     WHERE users.identity_issuer = auth_find_identity.issuer
       AND users.identity_subject = auth_find_identity.subject
  $$
"""

# Everything an administrator needs to see: a user from before this revision
# shows its old login until someone links it to an identity.
CREATE_AUTH_LIST_USERS = """
CREATE FUNCTION portled.auth_list_users()
  RETURNS TABLE (
    user_id uuid, identity_issuer text, identity_subject text, legacy_login text,
    status text, created_at timestamptz, disabled_at timestamptz
  )
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path = pg_catalog, portled
  AS $$
    SELECT id, identity_issuer, identity_subject, legacy_login, status,
           created_at, disabled_at
      FROM portled.users
     ORDER BY created_at, id
  $$
"""

# Each function, and the one role that may call it.
USER_LOOKUPS = {
    "portled.auth_find_identity(text, text)": (
        CREATE_AUTH_FIND_IDENTITY,
        "portled_api",
    ),
    "portled.auth_list_users()": (CREATE_AUTH_LIST_USERS, "portled_migrator"),
}
# Only the columns the functions read.
LOOKUP_COLUMNS = (
    "id, identity_issuer, identity_subject, legacy_login, status, created_at,"
    " disabled_at"
)
# The functions of revisions 0003 to 0005, which checked passwords, sessions
# and personal tokens.
CREDENTIAL_LOOKUPS = (
    "portled.auth_resolve_token(bytea, timestamptz)",
    "portled.auth_resolve_session(bytea, timestamptz, interval)",
    "portled.auth_find_login(text)",
    "portled.auth_list_users()",
)


def upgrade() -> None:
    drop_credentials()
    add_identities()
    create_user_lookups()


def downgrade() -> None:
    """Back to revision 0005, for development. The identity provider's identities
    are dropped. Every user keeps its ID and its data, and needs a password that
    no one has yet: an administrator of revision 0005 would set one."""
    for signature in USER_LOOKUPS:
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("REVOKE SELECT ON portled.users FROM portled_auth_lookup")
    op.drop_constraint("ck_users_identity", "users", schema="portled")
    op.drop_constraint(
        "uq_users_identity_issuer_identity_subject", "users", schema="portled"
    )
    op.drop_column("users", "identity_subject", schema="portled")
    op.drop_column("users", "identity_issuer", schema="portled")
    restore_logins()
    recreate_credentials()


def drop_credentials() -> None:
    """Keycloak keeps credentials and sessions now, so the tables and functions
    of revisions 0003 to 0005 go. Each user keeps its ID, status and data."""
    for signature in CREDENTIAL_LOOKUPS:
        op.execute(f"DROP FUNCTION {signature}")
    # Dropping a table drops its policies, and portled_auth_lookup's column
    # privileges on it.
    for table in ("api_tokens", "sessions", "login_throttle"):
        op.drop_table(table, schema="portled")
    # Revoking the table privilege revokes the column privileges with it.
    op.execute("REVOKE SELECT ON portled.users FROM portled_auth_lookup")
    op.drop_column("users", "password_hash", schema="portled")
    op.drop_column("users", "login", schema="portled")
    # The normalised login stays, only so an administrator can tell which
    # identity to link to which old user (docs/operations.md#linking-an-identity).
    op.alter_column(
        "users",
        "login_normalized",
        new_column_name="legacy_login",
        nullable=True,
        schema="portled",
    )
    op.execute(
        "ALTER TABLE portled.users"
        " RENAME CONSTRAINT uq_users_login_normalized TO uq_users_legacy_login"
    )


def add_identities() -> None:
    """The identity each user signs in as (docs/data-model.md#users). A user from
    before this revision has none until an administrator links one."""
    op.add_column("users", sa.Column("identity_issuer", sa.Text), schema="portled")
    op.add_column("users", sa.Column("identity_subject", sa.Text), schema="portled")
    # Unique across every owner: the index sees rows the row policy hides, so two
    # first requests of one identity can't make two users.
    op.create_unique_constraint(
        None, "users", ["identity_issuer", "identity_subject"], schema="portled"
    )
    op.create_check_constraint(
        "identity",
        "users",
        "(identity_issuer IS NULL) = (identity_subject IS NULL)",
        schema="portled",
    )


def create_user_lookups() -> None:
    """The definer functions, hardened as revision 0003 hardened its own: a fixed
    search_path, EXECUTE for one calling role only, and an owner role that can
    read only the columns they return. The ``auth_lookup`` policy on users, from
    revision 0003, stays."""
    op.execute(
        f"GRANT SELECT ({LOOKUP_COLUMNS}) ON portled.users TO portled_auth_lookup"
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


def restore_logins() -> None:
    """Revision 0005's login columns. A user made after this revision gets the
    login ``user-<its ID>``, and every user revision 0003's hash that no password
    matches.

    A forced row policy hides every row from a transaction without an owner,
    the migrator's too, so the table is unforced while it is filled in, as
    revision 0003 did.
    """
    op.execute(
        "ALTER TABLE portled.users"
        " RENAME CONSTRAINT uq_users_legacy_login TO uq_users_login_normalized"
    )
    op.alter_column(
        "users", "legacy_login", new_column_name="login_normalized", schema="portled"
    )
    op.add_column("users", sa.Column("login", sa.Text), schema="portled")
    op.add_column("users", sa.Column("password_hash", sa.Text), schema="portled")
    op.execute("ALTER TABLE portled.users NO FORCE ROW LEVEL SECURITY")
    op.get_bind().execute(
        sa.text(
            "UPDATE portled.users"
            "   SET login_normalized = coalesce("
            "         login_normalized, 'user-' || replace(id::text, '-', '')),"
            "       password_hash = :no_password"
        ),
        {"no_password": _revision("0003_user_provisioning").NO_PASSWORD},
    )
    op.execute("UPDATE portled.users SET login = login_normalized")
    op.execute("ALTER TABLE portled.users FORCE ROW LEVEL SECURITY")
    for column in ("login", "login_normalized", "password_hash"):
        op.alter_column("users", column, nullable=False, schema="portled")


def recreate_credentials() -> None:
    """The tables and functions of revisions 0003 to 0005, made by those
    revisions' own code, so the two can't drift apart."""
    user_provisioning = _revision("0003_user_provisioning")
    sessions = _revision("0004_sessions_and_login_throttle")
    api_tokens = _revision("0005_api_tokens")
    # Revision 0003 creates the policy as well as the functions that use it.
    op.execute("DROP POLICY auth_lookup ON portled.users")
    user_provisioning.create_user_lookups()
    sessions.create_sessions()
    sessions.create_login_throttle()
    sessions.create_session_lookup()
    api_tokens.create_api_tokens()
    api_tokens.create_token_lookup()


def _revision(name: str) -> ModuleType:
    """An earlier revision's module. Its name starts with a digit, so it can only
    be imported by name."""
    return importlib.import_module(f"src.migrations.versions.{name}")
