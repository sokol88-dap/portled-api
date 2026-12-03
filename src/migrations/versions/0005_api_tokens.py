"""Personal API tokens and the token lookup.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-03 21:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from src.migrations.helpers.grants import grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A Bearer token is resolved before any owner context exists, so this runs as
# portled_auth_lookup (docs/data-model.md#security-definer-functions). The caller
# passes the time from the app's clock, as for sessions, so tests can let a token
# expire without waiting. The users.status check is what cuts off every token
# of a disabled user.
CREATE_AUTH_RESOLVE_TOKEN = """
CREATE FUNCTION portled.auth_resolve_token(digest bytea, checked_at timestamptz)
  RETURNS TABLE (
    token_id uuid, owner_id uuid, login text, last_used_at timestamptz
  )
  LANGUAGE sql STABLE SECURITY DEFINER
  SET search_path = pg_catalog, portled
  AS $$
    SELECT api_tokens.id, api_tokens.owner_id, users.login, api_tokens.last_used_at
      FROM portled.api_tokens
      JOIN portled.users ON users.id = api_tokens.owner_id
     WHERE api_tokens.secret_digest = auth_resolve_token.digest
       AND api_tokens.revoked_at IS NULL
       AND api_tokens.expires_at > auth_resolve_token.checked_at
       AND users.status = 'active'
  $$
"""
RESOLVE_TOKEN = "portled.auth_resolve_token(bytea, timestamptz)"
# Only the columns the function reads. It reads users.login and users.status,
# which revision 0003 granted.
LOOKUP_COLUMNS = "id, owner_id, secret_digest, expires_at, revoked_at, last_used_at"


def upgrade() -> None:
    create_api_tokens()
    create_token_lookup()


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {RESOLVE_TOKEN}")
    op.execute("DROP POLICY auth_lookup ON portled.api_tokens")
    # Dropping the table drops portled_auth_lookup's column privileges with it.
    op.drop_table("api_tokens", schema="portled")


def create_api_tokens() -> None:
    """One row per personal API token (docs/data-model.md#authentication). The
    times come from the app's clock, so none has a server default."""
    api_tokens = op.create_table(
        "api_tokens",
        sa.Column(
            "owner_id", sa.Uuid, sa.ForeignKey("portled.users.id"), nullable=False
        ),
        sa.Column("id", sa.Uuid, primary_key=True, server_default=sa.text("uuidv7()")),
        sa.Column("name", sa.Text, nullable=False),
        # The SHA-256 of the token, never the token itself.
        sa.Column("secret_digest", sa.LargeBinary, nullable=False, unique=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("last_used_at", sa.TIMESTAMP(timezone=True)),
        sa.UniqueConstraint("owner_id", "id"),
        schema="portled",
    )
    enable_owner_rls(api_tokens)
    grant_runtime(api_tokens, api=["SELECT", "INSERT", "UPDATE"], worker=[])


def create_token_lookup() -> None:
    """``auth_resolve_token``, hardened as revision 0004 hardened the session
    lookup: a fixed search_path, EXECUTE for ``portled_api`` only, and an owner
    role that reads only the columns it needs."""
    op.execute(
        f"GRANT SELECT ({LOOKUP_COLUMNS}) ON portled.api_tokens TO portled_auth_lookup"
    )
    op.execute(
        "CREATE POLICY auth_lookup ON portled.api_tokens FOR SELECT"
        " TO portled_auth_lookup USING (true)"
    )
    # Giving a function to a role needs that role to have CREATE on the schema.
    # It has it only inside this transaction, so it can never create anything.
    op.execute("GRANT CREATE ON SCHEMA portled TO portled_auth_lookup")
    op.execute(CREATE_AUTH_RESOLVE_TOKEN)
    op.execute(f"ALTER FUNCTION {RESOLVE_TOKEN} OWNER TO portled_auth_lookup")
    op.execute("REVOKE CREATE ON SCHEMA portled FROM portled_auth_lookup")
    # The new owner grants EXECUTE. A grant the migrator gave itself before the
    # hand-over would pass to the new owner along with the function.
    op.execute("SET LOCAL ROLE portled_auth_lookup")
    op.execute(f"REVOKE EXECUTE ON FUNCTION {RESOLVE_TOKEN} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RESOLVE_TOKEN} TO portled_api")
    op.execute("RESET ROLE")
