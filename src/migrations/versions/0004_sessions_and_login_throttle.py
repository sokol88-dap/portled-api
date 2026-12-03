"""Browser sessions, the sign-in throttle and the session lookup.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-02 19:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from src.migrations.helpers.grants import grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A cookie is resolved before any owner context exists, so this runs as
# portled_auth_lookup (docs/data-model.md#security-definer-functions). The caller
# passes the time and the idle timeout: the time comes from the app's clock, and
# the timeout is the app's setting. The arguments are qualified with the
# function's name, as in revision 0003.
CREATE_AUTH_RESOLVE_SESSION = """
CREATE FUNCTION portled.auth_resolve_session(
    digest bytea, checked_at timestamptz, idle_timeout interval
)
  RETURNS TABLE (
    session_id uuid, owner_id uuid, login text, last_seen_at timestamptz
  )
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path = pg_catalog, portled
  AS $$
    SELECT sessions.id, sessions.owner_id, users.login, sessions.last_seen_at
      FROM portled.sessions
      JOIN portled.users ON users.id = sessions.owner_id
     WHERE sessions.secret_digest = auth_resolve_session.digest
       AND sessions.revoked_at IS NULL
       AND sessions.expires_at > auth_resolve_session.checked_at
       AND sessions.last_seen_at
           > auth_resolve_session.checked_at - auth_resolve_session.idle_timeout
       AND users.status = 'active'
  $$
"""
RESOLVE_SESSION = "portled.auth_resolve_session(bytea, timestamptz, interval)"
# Only the columns the function reads. It reads users.login, which revision 0003
# granted.
LOOKUP_COLUMNS = "id, owner_id, secret_digest, expires_at, last_seen_at, revoked_at"


def upgrade() -> None:
    create_sessions()
    create_login_throttle()
    create_session_lookup()


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {RESOLVE_SESSION}")
    op.execute("DROP POLICY auth_lookup ON portled.sessions")
    op.drop_table("login_throttle", schema="portled")
    # Dropping the table drops portled_auth_lookup's column privileges with it.
    op.drop_table("sessions", schema="portled")


def create_sessions() -> None:
    """One row per browser session (docs/data-model.md#authentication). The
    times come from the app's clock, so none has a server default."""
    sessions = op.create_table(
        "sessions",
        sa.Column(
            "owner_id", sa.Uuid, sa.ForeignKey("portled.users.id"), nullable=False
        ),
        sa.Column("id", sa.Uuid, primary_key=True, server_default=sa.text("uuidv7()")),
        # The SHA-256 of the cookie's secret, never the secret itself.
        sa.Column("secret_digest", sa.LargeBinary, nullable=False, unique=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.TIMESTAMP(timezone=True)),
        sa.UniqueConstraint("owner_id", "id"),
        schema="portled",
    )
    enable_owner_rls(sessions)
    grant_runtime(sessions, api=["SELECT", "INSERT", "UPDATE"], worker=[])


def create_login_throttle() -> None:
    """Failed sign-ins per login and per client address, in fixed windows
    (docs/decisions/0008-db-backed-login-throttle.md). It holds no owner data,
    so it has no row policy."""
    login_throttle = op.create_table(
        "login_throttle",
        sa.Column("scope", sa.Text, primary_key=True),
        # An HMAC of the normalised login or of the address, never the key itself.
        sa.Column("key_digest", sa.LargeBinary, primary_key=True),
        sa.Column("window_started_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("failures", sa.Integer, nullable=False),
        sa.CheckConstraint("scope IN ('login', 'ip')", name="scope"),
        schema="portled",
    )
    # Finds the rows whose window has ended, oldest first, for the bounded
    # cleanup that runs with each sign-in attempt.
    op.create_index(
        "ix_login_throttle_window_started_at",
        "login_throttle",
        ["window_started_at"],
        schema="portled",
    )
    grant_runtime(
        login_throttle, api=["SELECT", "INSERT", "UPDATE", "DELETE"], worker=[]
    )


def create_session_lookup() -> None:
    """``auth_resolve_session``, hardened as revision 0003 hardened the user
    lookups: a fixed search_path, EXECUTE for ``portled_api`` only, and an owner
    role that reads only the columns it needs."""
    op.execute(
        f"GRANT SELECT ({LOOKUP_COLUMNS}) ON portled.sessions TO portled_auth_lookup"
    )
    op.execute(
        "CREATE POLICY auth_lookup ON portled.sessions FOR SELECT"
        " TO portled_auth_lookup USING (true)"
    )
    # Giving a function to a role needs that role to have CREATE on the schema.
    # It has it only inside this transaction, so it can never create anything.
    op.execute("GRANT CREATE ON SCHEMA portled TO portled_auth_lookup")
    op.execute(CREATE_AUTH_RESOLVE_SESSION)
    op.execute(f"ALTER FUNCTION {RESOLVE_SESSION} OWNER TO portled_auth_lookup")
    op.execute("REVOKE CREATE ON SCHEMA portled FROM portled_auth_lookup")
    # The new owner grants EXECUTE. A grant the migrator gave itself before the
    # hand-over would pass to the new owner along with the function.
    op.execute("SET LOCAL ROLE portled_auth_lookup")
    op.execute(f"REVOKE EXECUTE ON FUNCTION {RESOLVE_SESSION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RESOLVE_SESSION} TO portled_api")
    op.execute("RESET ROLE")
