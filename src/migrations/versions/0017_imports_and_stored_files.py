"""Stored originals and their import jobs, each isolated by owner.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-16 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from src.migrations.helpers.columns import id_column, owner_column
from src.migrations.helpers.grants import grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STAGES = (
    "'queued', 'reading', 'extracting', 'checking', 'review', 'committed', 'failed'"
)


def upgrade() -> None:
    stored_files = op.create_table(
        "stored_files",
        owner_column(),
        id_column(),
        sa.Column("sha256", sa.LargeBinary, nullable=False),
        sa.Column("size_bytes", sa.BigInteger, nullable=False),
        sa.Column("storage_key", sa.Text, nullable=False),
        sa.Column("storage_state", sa.Text, nullable=False),
        sa.Column("original_filename", sa.Text, nullable=False),
        sa.Column("declared_content_type", sa.Text, nullable=False),
        # The time of each touch, not of its transaction: the sweep deletes only a
        # row nothing touched since its grace period began.
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.clock_timestamp(),
        ),
        sa.UniqueConstraint("owner_id", "id"),
        # Identical bytes of two owners make two independent files.
        sa.UniqueConstraint("owner_id", "sha256"),
        sa.UniqueConstraint("storage_key"),
        sa.CheckConstraint("octet_length(sha256) = 32", name="sha256"),
        sa.CheckConstraint("size_bytes > 0", name="size_bytes"),
        sa.CheckConstraint(
            "storage_state IN ('pending', 'stored', 'missing', 'corrupt')",
            name="storage_state",
        ),
        # A key is built from server-generated IDs only, never a client's filename.
        sa.CheckConstraint(
            "storage_key = 'owners/' || owner_id || '/originals/' || id",
            name="storage_key",
        ),
        schema="portled",
    )
    enable_owner_rls(stored_files)
    grant_runtime(stored_files, api=["SELECT", "INSERT", "UPDATE"], worker=[])

    import_jobs = op.create_table(
        "import_jobs",
        owner_column(),
        id_column(),
        sa.Column("job_type", sa.Text, nullable=False),
        sa.Column("file_id", sa.Uuid, nullable=False),
        sa.Column("account_hint_id", sa.Uuid),
        sa.Column("language", sa.Text),
        sa.Column("stage", sa.Text, nullable=False),
        sa.Column("queued_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("next_claim_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("duplicate_of_id", sa.Uuid),
        sa.Column("failure_reason", sa.Text),
        sa.Column("failure_detail", sa.Text),
        sa.UniqueConstraint("owner_id", "id"),
        sa.ForeignKeyConstraint(
            ["owner_id", "file_id"],
            ["portled.stored_files.owner_id", "portled.stored_files.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "account_hint_id"],
            ["portled.accounts.owner_id", "portled.accounts.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "duplicate_of_id"],
            ["portled.import_jobs.owner_id", "portled.import_jobs.id"],
        ),
        sa.CheckConstraint("job_type IN ('document_extraction')", name="job_type"),
        sa.CheckConstraint(f"stage IN ({STAGES})", name="stage"),
        sa.CheckConstraint("language ~ '^[a-z]{2}$'", name="language"),
        sa.CheckConstraint(
            "(stage = 'failed') = (failure_reason IS NOT NULL)", name="failure_reason"
        ),
        schema="portled",
    )
    # A file's imports: the earliest is what a reupload duplicates, and a missing
    # original fails the open ones.
    op.create_index(
        "ix_import_jobs_owner_id_file_id",
        "import_jobs",
        ["owner_id", "file_id"],
        schema="portled",
    )
    enable_owner_rls(import_jobs)
    grant_runtime(import_jobs, api=["SELECT", "INSERT", "UPDATE"], worker=[])


def downgrade() -> None:
    op.drop_table("import_jobs", schema="portled")
    op.drop_table("stored_files", schema="portled")
