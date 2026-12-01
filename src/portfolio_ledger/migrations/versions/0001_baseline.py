"""Baseline: schema portled, current_owner_id() and the ISO reference tables.

Revision ID: 0001
Revises:
Create Date: 2026-12-01 19:32:57.296687
"""

import csv
from collections.abc import Sequence
from importlib.resources import files

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Package data, so migrating never needs the network. These files belong to this
# revision: a newer ISO list arrives in a new revision, never as an edit here.
REFERENCE_DATA = files("portfolio_ledger") / "migrations" / "data"

# docs/data-model.md#roles-bootstrap-and-grants: stop unless the bootstrap has
# created both runtime roles, and neither can bypass row-level security.
ASSERT_RUNTIME_ROLES_ARE_UNPRIVILEGED = """
DO $$
DECLARE
  missing text;
  privileged text;
BEGIN
  SELECT string_agg(role_name, ', ') INTO missing
    FROM unnest(ARRAY['portled_api', 'portled_worker']) AS role_name
   WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = role_name);
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'runtime roles missing: % (run deploy/postgres/bootstrap-roles.sql)',
      missing;
  END IF;

  SELECT string_agg(rolname, ', ') INTO privileged
    FROM pg_roles
   WHERE rolname IN ('portled_api', 'portled_worker') AND (rolsuper OR rolbypassrls);
  IF privileged IS NOT NULL THEN
    RAISE EXCEPTION 'runtime roles must have neither SUPERUSER nor BYPASSRLS: %',
      privileged;
  END IF;
END
$$
"""

# Exactly as docs/data-model.md#row-level-security shows it.
CREATE_CURRENT_OWNER_ID = """
CREATE FUNCTION portled.current_owner_id() RETURNS uuid
  LANGUAGE sql STABLE PARALLEL SAFE
  AS $$ SELECT nullif(current_setting('app.owner_id', true), '')::uuid $$;
"""


def read_reference_data(file_name: str) -> list[dict[str, str]]:
    lines = (REFERENCE_DATA / file_name).read_text(encoding="utf-8").splitlines()
    return list(csv.DictReader(lines))


def iso_currencies() -> list[dict[str, str | int | None]]:
    """ISO 4217 codes. Minor units are NULL where the list says N.A., as for gold."""
    return [
        {
            "code": row["code"],
            "name": row["name"],
            "minor_units": int(row["minor_units"]) if row["minor_units"] else None,
        }
        for row in read_reference_data("iso4217_currencies.csv")
    ]


def upgrade() -> None:
    op.execute(ASSERT_RUNTIME_ROLES_ARE_UNPRIVILEGED)
    op.execute("CREATE SCHEMA portled")
    op.execute(CREATE_CURRENT_OWNER_ID)
    op.execute("GRANT USAGE ON SCHEMA portled TO portled_api, portled_worker")

    currencies = op.create_table(
        "ref_currencies",
        sa.Column("code", sa.String(3), primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("minor_units", sa.SmallInteger),
        schema="portled",
    )
    countries = op.create_table(
        "ref_countries",
        sa.Column("code", sa.String(2), primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        schema="portled",
    )
    op.bulk_insert(currencies, iso_currencies())
    op.bulk_insert(countries, read_reference_data("iso3166_1_countries.csv"))
    op.execute(
        "GRANT SELECT ON portled.ref_currencies, portled.ref_countries"
        " TO portled_api, portled_worker"
    )

    # The readiness check compares this table with the head shipped in the package.
    op.execute("GRANT SELECT ON alembic_version TO portled_api")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON alembic_version FROM portled_api")
    op.drop_table("ref_countries", schema="portled")
    op.drop_table("ref_currencies", schema="portled")
    op.execute("DROP FUNCTION portled.current_owner_id()")
    op.execute("DROP SCHEMA portled")
