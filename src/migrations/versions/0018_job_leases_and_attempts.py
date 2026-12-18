"""The job queue: leases, attempts and the claim (ADR-0021).

``claim_extraction_job`` takes the oldest claimable job across owners, so it runs as
``portled_job_dispatch``, which may read and write only what a claim needs. This
revision claims only jobs without a lease. Taking over an expired lease comes later.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-17 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from src.migrations.helpers.columns import id_column, owner_column
from src.migrations.helpers.grants import grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OPEN_STAGES = "'queued', 'reading', 'extracting', 'checking'"
CLAIM_EXTRACTION_JOB = (
    "portled.claim_extraction_job(text[], text, timestamptz, timestamptz, bytea)"
)
# One statement: the lease and the job's link to it are written together, and both
# foreign keys are checked once the statement ends. The CTE that picks the job is
# used twice, so it runs once, and the lease ID it makes is the same in both.
CREATE_CLAIM_EXTRACTION_JOB = f"""
CREATE FUNCTION portled.claim_extraction_job(
    job_types text[],
    holder text,
    claimed_at timestamptz,
    expires_at timestamptz,
    token_sha256 bytea
  )
  RETURNS TABLE (job_id uuid, owner_id uuid, lease_id uuid)
  LANGUAGE sql VOLATILE SECURITY DEFINER
  SET search_path = pg_catalog, portled
  AS $$
    WITH next_job AS (
      SELECT jobs.owner_id, jobs.id, uuidv7() AS lease_id
        FROM portled.import_jobs AS jobs
       WHERE jobs.job_type = ANY (claim_extraction_job.job_types)
         AND jobs.stage IN ({OPEN_STAGES})
         AND jobs.current_lease_id IS NULL
         AND jobs.next_claim_at <= claim_extraction_job.claimed_at
       ORDER BY jobs.next_claim_at, jobs.id
       LIMIT 1
         FOR UPDATE OF jobs SKIP LOCKED
    ), lease AS (
      INSERT INTO portled.job_leases
             (owner_id, id, job_id, token_sha256, holder, claimed_at, expires_at)
      SELECT next_job.owner_id, next_job.lease_id, next_job.id,
             claim_extraction_job.token_sha256, claim_extraction_job.holder,
             claim_extraction_job.claimed_at, claim_extraction_job.expires_at
        FROM next_job
    )
    UPDATE portled.import_jobs AS jobs
       SET current_lease_id = next_job.lease_id, stage = 'reading'
      FROM next_job
     WHERE jobs.owner_id = next_job.owner_id AND jobs.id = next_job.id
    RETURNING jobs.id, jobs.owner_id, next_job.lease_id
  $$
"""
# Column by column: the claim never reads a whole job, and never a lease.
DISPATCH_READS = "id, owner_id, job_type, stage, next_claim_at, current_lease_id"
DISPATCH_UPDATES = "stage, current_lease_id"
DISPATCH_INSERTS = "owner_id, id, job_id, token_sha256, holder, claimed_at, expires_at"
DISPATCH_POLICIES = {
    "job_dispatch_read": "portled.import_jobs FOR SELECT TO portled_job_dispatch"
    " USING (true)",
    "job_dispatch_claim": "portled.import_jobs FOR UPDATE TO portled_job_dispatch"
    " USING (true) WITH CHECK (true)",
    "job_dispatch_lease": "portled.job_leases FOR INSERT TO portled_job_dispatch"
    " WITH CHECK (true)",
}


def upgrade() -> None:
    op.add_column(
        "import_jobs", sa.Column("current_lease_id", sa.Uuid), schema="portled"
    )
    op.add_column(
        "import_jobs", sa.Column("current_attempt_id", sa.Uuid), schema="portled"
    )
    # The claim looks across owners, so this index doesn't start with owner_id.
    op.create_index(
        "ix_import_jobs_claim",
        "import_jobs",
        ["job_type", "next_claim_at", "id"],
        schema="portled",
        postgresql_where=sa.text(f"stage IN ({OPEN_STAGES})"),
    )
    create_attempts()
    create_leases()
    op.create_foreign_key(
        None,
        "import_jobs",
        "job_leases",
        ["owner_id", "current_lease_id"],
        ["owner_id", "id"],
        source_schema="portled",
        referent_schema="portled",
    )
    op.create_foreign_key(
        None,
        "import_jobs",
        "import_attempts",
        ["owner_id", "current_attempt_id"],
        ["owner_id", "id"],
        source_schema="portled",
        referent_schema="portled",
    )
    create_claim_function()


def create_attempts() -> None:
    import_attempts = op.create_table(
        "import_attempts",
        owner_column(),
        id_column(),
        sa.Column("job_id", sa.Uuid, nullable=False),
        sa.Column("attempt_no", sa.Integer, nullable=False),
        sa.Column("file_id", sa.Uuid, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_id", "id"),
        sa.UniqueConstraint("owner_id", "job_id", "attempt_no"),
        sa.ForeignKeyConstraint(
            ["owner_id", "job_id"],
            ["portled.import_jobs.owner_id", "portled.import_jobs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "file_id"],
            ["portled.stored_files.owner_id", "portled.stored_files.id"],
        ),
        sa.CheckConstraint("attempt_no > 0", name="attempt_no"),
        sa.CheckConstraint(
            "status IN ('open', 'completed', 'superseded', 'failed')", name="status"
        ),
        schema="portled",
    )
    # At most one open attempt per job.
    op.create_index(
        "ix_import_attempts_owner_id_job_id_open",
        "import_attempts",
        ["owner_id", "job_id"],
        unique=True,
        schema="portled",
        postgresql_where=sa.text("status = 'open'"),
    )
    enable_owner_rls(import_attempts)
    grant_runtime(import_attempts, api=["SELECT", "INSERT", "UPDATE"], worker=[])


def create_leases() -> None:
    job_leases = op.create_table(
        "job_leases",
        owner_column(),
        id_column(),
        sa.Column("job_id", sa.Uuid, nullable=False),
        # Set in the owner's transaction after the claim. A lease refused for
        # consent never gets one.
        sa.Column("attempt_id", sa.Uuid),
        sa.Column("token_sha256", sa.LargeBinary, nullable=False),
        sa.Column("holder", sa.Text, nullable=False),
        sa.Column("claimed_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("ended_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("end_reason", sa.Text),
        sa.UniqueConstraint("owner_id", "id"),
        # Finds a lease before any owner context exists.
        sa.UniqueConstraint("token_sha256"),
        sa.ForeignKeyConstraint(
            ["owner_id", "job_id"],
            ["portled.import_jobs.owner_id", "portled.import_jobs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "attempt_id"],
            ["portled.import_attempts.owner_id", "portled.import_attempts.id"],
        ),
        sa.CheckConstraint("octet_length(token_sha256) = 32", name="token_sha256"),
        sa.CheckConstraint("expires_at > claimed_at", name="expires_at"),
        sa.CheckConstraint(
            "end_reason IN ('completed', 'failed', 'released', 'expired',"
            " 'superseded')",
            name="end_reason",
        ),
        sa.CheckConstraint("(ended_at IS NULL) = (end_reason IS NULL)", name="ended"),
        schema="portled",
    )
    enable_owner_rls(job_leases)
    grant_runtime(job_leases, api=["SELECT", "INSERT", "UPDATE"], worker=[])


def create_claim_function() -> None:
    """Hardened as the auth lookups are (docs/data-model.md#security-definer-
    functions): its role owns it, and only the API may execute it."""
    op.execute("GRANT USAGE ON SCHEMA portled TO portled_job_dispatch")
    op.execute(
        f"GRANT SELECT ({DISPATCH_READS}), UPDATE ({DISPATCH_UPDATES})"
        " ON portled.import_jobs TO portled_job_dispatch"
    )
    op.execute(
        f"GRANT INSERT ({DISPATCH_INSERTS}) ON portled.job_leases"
        " TO portled_job_dispatch"
    )
    for name, rule in DISPATCH_POLICIES.items():
        op.execute(f"CREATE POLICY {name} ON {rule}")
    op.execute("GRANT CREATE ON SCHEMA portled TO portled_job_dispatch")
    op.execute(CREATE_CLAIM_EXTRACTION_JOB)
    op.execute(f"ALTER FUNCTION {CLAIM_EXTRACTION_JOB} OWNER TO portled_job_dispatch")
    op.execute("REVOKE CREATE ON SCHEMA portled FROM portled_job_dispatch")
    op.execute("SET LOCAL ROLE portled_job_dispatch")
    op.execute(f"REVOKE EXECUTE ON FUNCTION {CLAIM_EXTRACTION_JOB} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CLAIM_EXTRACTION_JOB} TO portled_api")
    op.execute("RESET ROLE")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {CLAIM_EXTRACTION_JOB}")
    op.execute("DROP POLICY job_dispatch_read ON portled.import_jobs")
    op.execute("DROP POLICY job_dispatch_claim ON portled.import_jobs")
    # Revoking on the table revokes the column privileges too.
    op.execute("REVOKE ALL ON portled.import_jobs FROM portled_job_dispatch")
    op.execute("REVOKE USAGE ON SCHEMA portled FROM portled_job_dispatch")
    op.drop_constraint(
        "fk_import_jobs_owner_id_current_attempt_id_import_attempts",
        "import_jobs",
        schema="portled",
    )
    op.drop_constraint(
        "fk_import_jobs_owner_id_current_lease_id_job_leases",
        "import_jobs",
        schema="portled",
    )
    op.drop_table("job_leases", schema="portled")
    op.drop_table("import_attempts", schema="portled")
    op.drop_index("ix_import_jobs_claim", "import_jobs", schema="portled")
    op.drop_column("import_jobs", "current_attempt_id", schema="portled")
    op.drop_column("import_jobs", "current_lease_id", schema="portled")
