"""Provider identities replace logins, passwords, sessions and tokens (ADR-0017).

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

# Runs as portled_auth_lookup: the API finds the user before any owner context.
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

USER_LOOKUPS = {
    "portled.auth_find_identity(text, text)": (
        CREATE_AUTH_FIND_IDENTITY,
        "portled_api",
    ),
    "portled.auth_list_users()": (CREATE_AUTH_LIST_USERS, "portled_migrator"),
}
LOOKUP_COLUMNS = (
    "id, identity_issuer, identity_subject, legacy_login, status, created_at,"
    " disabled_at"
)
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
    """For development only: identities are dropped, and users need new passwords."""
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
    for signature in CREDENTIAL_LOOKUPS:
        op.execute(f"DROP FUNCTION {signature}")
    for table in ("api_tokens", "sessions", "login_throttle"):
        op.drop_table(table, schema="portled")
    op.execute("REVOKE SELECT ON portled.users FROM portled_auth_lookup")
    op.drop_column("users", "password_hash", schema="portled")
    op.drop_column("users", "login", schema="portled")
    # Kept only so an administrator can tell which identity to link to whom.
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
    op.add_column("users", sa.Column("identity_issuer", sa.Text), schema="portled")
    op.add_column("users", sa.Column("identity_subject", sa.Text), schema="portled")
    # Unique across owners, so two first requests of one identity make one user.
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
    """Hardened as revision 0003's lookups. Its ``auth_lookup`` policy stays."""
    op.execute(
        f"GRANT SELECT ({LOOKUP_COLUMNS}) ON portled.users TO portled_auth_lookup"
    )
    op.execute("GRANT CREATE ON SCHEMA portled TO portled_auth_lookup")
    for signature, (create, _) in USER_LOOKUPS.items():
        op.execute(create)
        op.execute(f"ALTER FUNCTION {signature} OWNER TO portled_auth_lookup")
    op.execute("REVOKE CREATE ON SCHEMA portled FROM portled_auth_lookup")
    op.execute("SET LOCAL ROLE portled_auth_lookup")
    for signature, (_, caller) in USER_LOOKUPS.items():
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {caller}")
    op.execute("RESET ROLE")


def restore_logins() -> None:
    """Revision 0005's login columns. Newer users get the login ``user-<ID>``.

    The table is unforced while it is filled in, as revision 0003 did.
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
    """Made by those revisions' own code, so the two can't drift apart."""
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
    """``import`` can't name a module that starts with a digit."""
    return importlib.import_module(f"src.migrations.versions.{name}")
