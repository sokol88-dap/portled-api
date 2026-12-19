"""Lease lookup, takeover and retries (ADR-0021).

``claim_extraction_job`` now takes over an expired lease, counts a technical failure
for one that saved nothing, and fails a job at the limit. ``job_lease_for_token``
finds the lease of a token before any owner context exists. Both run as
``portled_job_dispatch``, which may read and write only what they need.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-18 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0019"
down_revision: str | Sequence[str] | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OPEN_STAGES = "'queued', 'reading', 'extracting', 'checking'"
CLAIM_EXTRACTION_JOB = (
    "portled.claim_extraction_job(text[], text, timestamptz, timestamptz, bytea,"
    " integer)"
)
JOB_LEASE_FOR_TOKEN = "portled.job_lease_for_token(bytea)"
# The sentence imports/core/retries.py::exhausted_detail writes for this code.
EXHAUSTED_DETAIL = (
    "Extraction kept failing with technical errors, the last one lease_expired."
    " Upload the file again later."
)
# Each statement after the first reads what committed before it: a heartbeat may
# renew a lease between the search's snapshot and its lock on the job, so the lease
# is ended only if it has still expired. Every column is qualified, because the
# result's names are variables here too. A row names each expired lease it ended,
# and a job it failed at the limit has no new lease, so the API can log both.
CREATE_CLAIM_EXTRACTION_JOB = f"""
CREATE FUNCTION portled.claim_extraction_job(
    job_types text[],
    holder text,
    claimed_at timestamptz,
    expires_at timestamptz,
    token_sha256 bytea,
    max_technical_failures integer
  )
  RETURNS TABLE (job_id uuid, owner_id uuid, lease_id uuid, expired_lease_id uuid)
  LANGUAGE plpgsql VOLATILE SECURITY DEFINER
  SET search_path = pg_catalog, portled
  AS $$
  DECLARE
    next_job record;
    progressed boolean;
    failures integer;
    new_lease_id uuid;
    ended_lease_id uuid;
  BEGIN
    LOOP
      ended_lease_id := NULL;
      SELECT jobs.owner_id, jobs.id, jobs.current_lease_id, jobs.current_attempt_id
        INTO next_job
        FROM portled.import_jobs AS jobs
        LEFT JOIN portled.job_leases AS leases
          ON leases.owner_id = jobs.owner_id AND leases.id = jobs.current_lease_id
       WHERE jobs.job_type = ANY (claim_extraction_job.job_types)
         AND jobs.stage IN ({OPEN_STAGES})
         AND jobs.next_claim_at <= claim_extraction_job.claimed_at
         AND (jobs.current_lease_id IS NULL
              OR leases.expires_at <= claim_extraction_job.claimed_at)
       ORDER BY jobs.next_claim_at, jobs.id
       LIMIT 1
         FOR UPDATE OF jobs SKIP LOCKED;
      IF NOT FOUND THEN
        RETURN;
      END IF;
      IF next_job.current_lease_id IS NOT NULL THEN
        UPDATE portled.job_leases AS leases
           SET ended_at = claim_extraction_job.claimed_at, end_reason = 'expired'
         WHERE leases.owner_id = next_job.owner_id
           AND leases.id = next_job.current_lease_id
           AND leases.ended_at IS NULL
           AND leases.expires_at <= claim_extraction_job.claimed_at
        RETURNING leases.progressed INTO progressed;
        CONTINUE WHEN NOT FOUND;
        ended_lease_id := next_job.current_lease_id;
        IF NOT progressed THEN
          UPDATE portled.import_jobs AS jobs
             SET technical_failures = jobs.technical_failures + 1,
                 last_failure_code = 'lease_expired'
           WHERE jobs.owner_id = next_job.owner_id AND jobs.id = next_job.id
          RETURNING jobs.technical_failures INTO failures;
          IF failures >= claim_extraction_job.max_technical_failures THEN
            UPDATE portled.import_jobs AS jobs
               SET stage = 'failed',
                   failure_reason = 'extraction_retries_exhausted',
                   failure_detail = '{EXHAUSTED_DETAIL}',
                   current_lease_id = NULL
             WHERE jobs.owner_id = next_job.owner_id AND jobs.id = next_job.id;
            UPDATE portled.import_attempts AS attempts
               SET status = 'failed'
             WHERE attempts.owner_id = next_job.owner_id
               AND attempts.id = next_job.current_attempt_id
               AND attempts.status = 'open';
            RETURN QUERY
              SELECT next_job.id, next_job.owner_id, NULL::uuid, ended_lease_id;
            CONTINUE;
          END IF;
        END IF;
      END IF;
      new_lease_id := uuidv7();
      INSERT INTO portled.job_leases
             (owner_id, id, job_id, token_sha256, holder, claimed_at, expires_at,
              duration_seconds)
      VALUES (next_job.owner_id, new_lease_id, next_job.id,
              claim_extraction_job.token_sha256, claim_extraction_job.holder,
              claim_extraction_job.claimed_at, claim_extraction_job.expires_at,
              extract(epoch FROM claim_extraction_job.expires_at
                                 - claim_extraction_job.claimed_at)::integer);
      UPDATE portled.import_jobs AS jobs
         SET current_lease_id = new_lease_id, stage = 'reading'
       WHERE jobs.owner_id = next_job.owner_id AND jobs.id = next_job.id;
      RETURN QUERY
        SELECT next_job.id, next_job.owner_id, new_lease_id, ended_lease_id;
      RETURN;
    END LOOP;
  END
  $$
"""
# An exact match on a 256-bit hash, so it can't list jobs.
CREATE_JOB_LEASE_FOR_TOKEN = """
CREATE FUNCTION portled.job_lease_for_token(token_sha256 bytea)
  RETURNS TABLE (job_id uuid, owner_id uuid, lease_id uuid)
  LANGUAGE sql STABLE STRICT SECURITY DEFINER
  SET search_path = pg_catalog, portled
  AS $$
    SELECT leases.job_id, leases.owner_id, leases.id
      FROM portled.job_leases AS leases
     WHERE leases.token_sha256 = job_lease_for_token.token_sha256
  $$
"""
# Column by column, beyond what revision 0018 granted.
DISPATCH_GRANTS = {
    "portled.import_jobs": "SELECT (current_attempt_id, technical_failures),"
    " UPDATE (technical_failures, last_failure_code, failure_reason, failure_detail)",
    "portled.job_leases": "INSERT (duration_seconds), SELECT (owner_id, id, job_id,"
    " token_sha256, expires_at, progressed, ended_at), UPDATE (ended_at, end_reason)",
    "portled.import_attempts": "SELECT (owner_id, id, status), UPDATE (status)",
}
DISPATCH_POLICIES = {
    "job_dispatch_find": (
        "portled.job_leases",
        "FOR SELECT TO portled_job_dispatch USING (true)",
    ),
    "job_dispatch_expire": (
        "portled.job_leases",
        "FOR UPDATE TO portled_job_dispatch USING (true) WITH CHECK (true)",
    ),
    "job_dispatch_attempt_read": (
        "portled.import_attempts",
        "FOR SELECT TO portled_job_dispatch USING (true)",
    ),
    "job_dispatch_attempt_fail": (
        "portled.import_attempts",
        "FOR UPDATE TO portled_job_dispatch USING (true) WITH CHECK (true)",
    ),
}

# Revision 0018's claim, as it was, for the downgrade.
CLAIM_EXTRACTION_JOB_0018 = (
    "portled.claim_extraction_job(text[], text, timestamptz, timestamptz, bytea)"
)
CREATE_CLAIM_EXTRACTION_JOB_0018 = f"""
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


def upgrade() -> None:
    add_job_columns()
    add_lease_columns()
    add_attempt_columns()
    op.execute(f"DROP FUNCTION {CLAIM_EXTRACTION_JOB_0018}")
    for table, privileges in DISPATCH_GRANTS.items():
        op.execute(f"GRANT {privileges} ON {table} TO portled_job_dispatch")
    for name, (table, rule) in DISPATCH_POLICIES.items():
        op.execute(f"CREATE POLICY {name} ON {table} {rule}")
    hand_over(
        {
            CLAIM_EXTRACTION_JOB: CREATE_CLAIM_EXTRACTION_JOB,
            JOB_LEASE_FOR_TOKEN: CREATE_JOB_LEASE_FOR_TOKEN,
        }
    )


def add_job_columns() -> None:
    op.add_column(
        "import_jobs",
        sa.Column("technical_failures", sa.Integer, server_default="0", nullable=False),
        schema="portled",
    )
    op.add_column(
        "import_jobs", sa.Column("last_failure_code", sa.Text), schema="portled"
    )
    op.create_check_constraint(
        "technical_failures", "import_jobs", "technical_failures >= 0", schema="portled"
    )


def add_lease_columns() -> None:
    add_lease_duration()
    # A lease that saved a chunk made progress: its expiry costs no retry.
    op.add_column(
        "job_leases",
        sa.Column("progressed", sa.Boolean, server_default="false", nullable=False),
        schema="portled",
    )
    # The end of complete, fail or release, for a repeated request to get again.
    op.add_column(
        "job_leases", sa.Column("end_digest", sa.LargeBinary), schema="portled"
    )
    op.add_column("job_leases", sa.Column("end_response", JSONB), schema="portled")
    op.create_check_constraint(
        "end_digest", "job_leases", "octet_length(end_digest) = 32", schema="portled"
    )
    op.create_check_constraint(
        "stored_end",
        "job_leases",
        "(end_digest IS NULL) = (end_response IS NULL)"
        " AND (end_digest IS NULL OR ended_at IS NOT NULL)",
        schema="portled",
    )


def add_lease_duration() -> None:
    """The duration the claim granted, which every renewal extends the lease by: the
    extractor schedules its heartbeats from it. A lease of revision 0018 was never
    renewed, so its own expiry says what it was granted. The row policy is unforced
    inside this transaction for that, as revision 0014 did."""
    op.add_column(
        "job_leases", sa.Column("duration_seconds", sa.Integer), schema="portled"
    )
    op.execute("ALTER TABLE portled.job_leases NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "UPDATE portled.job_leases"
        " SET duration_seconds = extract(epoch FROM expires_at - claimed_at)::integer"
    )
    op.execute("ALTER TABLE portled.job_leases FORCE ROW LEVEL SECURITY")
    op.alter_column("job_leases", "duration_seconds", nullable=False, schema="portled")
    op.create_check_constraint(
        "duration_seconds", "job_leases", "duration_seconds > 0", schema="portled"
    )


def add_attempt_columns() -> None:
    """An attempt made before this revision is taken as external, so the owner's
    consent is checked for it."""
    op.add_column(
        "import_attempts",
        sa.Column(
            "inference_location", sa.Text, server_default="external", nullable=False
        ),
        schema="portled",
    )
    op.alter_column(
        "import_attempts", "inference_location", server_default=None, schema="portled"
    )
    op.create_check_constraint(
        "inference_location",
        "import_attempts",
        "inference_location IN ('local', 'external')",
        schema="portled",
    )


def hand_over(functions: dict[str, str]) -> None:
    """Hardened as the auth lookups are (docs/data-model.md#security-definer-
    functions): its role owns each function, and only the API may execute it."""
    op.execute("GRANT CREATE ON SCHEMA portled TO portled_job_dispatch")
    for signature, create in functions.items():
        op.execute(create)
        op.execute(f"ALTER FUNCTION {signature} OWNER TO portled_job_dispatch")
    op.execute("REVOKE CREATE ON SCHEMA portled FROM portled_job_dispatch")
    op.execute("SET LOCAL ROLE portled_job_dispatch")
    for signature in functions:
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO portled_api")
    op.execute("RESET ROLE")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {JOB_LEASE_FOR_TOKEN}")
    op.execute(f"DROP FUNCTION {CLAIM_EXTRACTION_JOB}")
    for name, (table, _) in DISPATCH_POLICIES.items():
        op.execute(f"DROP POLICY {name} ON {table}")
    for table, privileges in DISPATCH_GRANTS.items():
        op.execute(f"REVOKE {privileges} ON {table} FROM portled_job_dispatch")
    op.drop_column("import_attempts", "inference_location", schema="portled")
    for column in ("end_response", "end_digest", "progressed", "duration_seconds"):
        op.drop_column("job_leases", column, schema="portled")
    for column in ("last_failure_code", "technical_failures"):
        op.drop_column("import_jobs", column, schema="portled")
    hand_over({CLAIM_EXTRACTION_JOB_0018: CREATE_CLAIM_EXTRACTION_JOB_0018})
