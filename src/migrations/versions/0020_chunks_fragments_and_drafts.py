"""Extraction results: chunks, fragments, account refs, draft items and evidence,
and the versions an attempt's results come from (docs/data-model.md#imports).

An attempt made before this revision has no versions and no checkpoint key, so no
claim resumes it: the next claim supersedes it.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-19 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from src.migrations.helpers.columns import id_column, owner_column
from src.migrations.helpers.grants import grant_runtime
from src.migrations.helpers.rls import enable_owner_rls

revision: str = "0020"
down_revision: str | Sequence[str] | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VERSION_COLUMNS = (
    "extractor_version",
    "reader_version",
    "chunking_version",
    "schema_version",
    "instruction_version",
    "model_identifier",
)
RECORD_COLUMNS = ("coverage", "usage", "sections")
# Created in this order, dropped in the reverse.
TABLES = (
    "import_chunks",
    "document_fragments",
    "import_account_refs",
    "draft_items",
    "evidence_refs",
)


def upgrade() -> None:
    add_attempt_columns()
    op.add_column(
        "stored_files", sa.Column("detected_format", sa.Text), schema="portled"
    )
    op.create_check_constraint(
        "detected_format",
        "stored_files",
        "detected_format IN ('csv', 'xls', 'xlsx', 'pdf')",
        schema="portled",
    )
    create_chunks()
    create_fragments()
    create_account_refs()
    create_draft_items()
    create_evidence_refs()


def add_attempt_columns() -> None:
    for name in VERSION_COLUMNS:
        op.add_column("import_attempts", sa.Column(name, sa.Text), schema="portled")
    op.add_column(
        "import_attempts", sa.Column("checkpoint_key", sa.LargeBinary), schema="portled"
    )
    op.add_column(
        "import_attempts",
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True)),
        schema="portled",
    )
    for name in RECORD_COLUMNS:
        op.add_column("import_attempts", sa.Column(name, JSONB), schema="portled")
    op.create_check_constraint(
        "checkpoint_key",
        "import_attempts",
        "octet_length(checkpoint_key) = 32",
        schema="portled",
    )


def create_chunks() -> None:
    import_chunks = op.create_table(
        "import_chunks",
        owner_column(),
        id_column(),
        sa.Column("attempt_id", sa.Uuid, nullable=False),
        sa.Column("chunk_no", sa.Integer, nullable=False),
        sa.Column("digest", sa.LargeBinary, nullable=False),
        sa.Column("locator", sa.Text, nullable=False),
        sa.Column("result", JSONB, nullable=False),
        sa.Column("lease_id", sa.Uuid, nullable=False),
        sa.Column("saved_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_id", "id"),
        # The checkpoint: one chunk per number per attempt.
        sa.UniqueConstraint("owner_id", "attempt_id", "chunk_no"),
        sa.ForeignKeyConstraint(
            ["owner_id", "attempt_id"],
            ["portled.import_attempts.owner_id", "portled.import_attempts.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "lease_id"],
            ["portled.job_leases.owner_id", "portled.job_leases.id"],
        ),
        sa.CheckConstraint("chunk_no > 0", name="chunk_no"),
        sa.CheckConstraint("octet_length(digest) = 32", name="digest"),
        schema="portled",
    )
    enable_owner_rls(import_chunks)
    grant_runtime(import_chunks, api=["SELECT", "INSERT"], worker=[])


def create_fragments() -> None:
    document_fragments = op.create_table(
        "document_fragments",
        owner_column(),
        id_column(),
        sa.Column("attempt_id", sa.Uuid, nullable=False),
        sa.Column("chunk_no", sa.Integer, nullable=False),
        sa.Column("ref", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("locator", sa.Text, nullable=False),
        sa.Column("page", sa.Integer),
        sa.Column("bbox", JSONB),
        sa.Column("sheet", sa.Text),
        sa.Column("cell_range", sa.Text),
        sa.Column("row_start", sa.Integer),
        sa.Column("row_end", sa.Integer),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("cells", JSONB, nullable=False),
        sa.Column("ocr", sa.Boolean, nullable=False),
        sa.Column("ocr_confidence_pct", sa.Integer),
        sa.UniqueConstraint("owner_id", "id"),
        # A ref names one fragment in its attempt.
        sa.UniqueConstraint("owner_id", "attempt_id", "ref"),
        sa.ForeignKeyConstraint(
            ["owner_id", "attempt_id", "chunk_no"],
            [
                "portled.import_chunks.owner_id",
                "portled.import_chunks.attempt_id",
                "portled.import_chunks.chunk_no",
            ],
        ),
        sa.CheckConstraint(
            "kind IN ('cells', 'rows', 'text', 'table_row')", name="kind"
        ),
        schema="portled",
    )
    enable_owner_rls(document_fragments)
    grant_runtime(document_fragments, api=["SELECT", "INSERT"], worker=[])


def create_account_refs() -> None:
    import_account_refs = op.create_table(
        "import_account_refs",
        owner_column(),
        id_column(),
        sa.Column("job_id", sa.Uuid, nullable=False),
        sa.Column("attempt_id", sa.Uuid, nullable=False),
        sa.Column("ref", sa.Text, nullable=False),
        sa.Column("label", sa.Text),
        sa.Column("inferred", JSONB, nullable=False),
        sa.Column("mapped_account_id", sa.Uuid),
        sa.UniqueConstraint("owner_id", "id"),
        sa.UniqueConstraint("owner_id", "attempt_id", "ref"),
        sa.ForeignKeyConstraint(
            ["owner_id", "job_id"],
            ["portled.import_jobs.owner_id", "portled.import_jobs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "attempt_id"],
            ["portled.import_attempts.owner_id", "portled.import_attempts.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "mapped_account_id"],
            ["portled.accounts.owner_id", "portled.accounts.id"],
        ),
        schema="portled",
    )
    enable_owner_rls(import_account_refs)
    grant_runtime(import_account_refs, api=["SELECT", "INSERT"], worker=[])


def create_draft_items() -> None:
    draft_items = op.create_table(
        "draft_items",
        owner_column(),
        id_column(),
        sa.Column("job_id", sa.Uuid, nullable=False),
        sa.Column("attempt_id", sa.Uuid, nullable=False),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("chunk_no", sa.Integer, nullable=False),
        sa.Column("section_ref", sa.Text),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("type", sa.Text),
        sa.Column("account_ref", sa.Text),
        sa.Column("fields", JSONB, nullable=False),
        sa.UniqueConstraint("owner_id", "id"),
        # The merge numbers an attempt's items once.
        sa.UniqueConstraint("owner_id", "attempt_id", "seq"),
        sa.ForeignKeyConstraint(
            ["owner_id", "job_id"],
            ["portled.import_jobs.owner_id", "portled.import_jobs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "attempt_id", "chunk_no"],
            [
                "portled.import_chunks.owner_id",
                "portled.import_chunks.attempt_id",
                "portled.import_chunks.chunk_no",
            ],
        ),
        sa.CheckConstraint("seq > 0", name="seq"),
        sa.CheckConstraint(
            "kind IN ('operation', 'balance_snapshot', 'contract_terms',"
            " 'unclassified')",
            name="kind",
        ),
        schema="portled",
    )
    enable_owner_rls(draft_items)
    grant_runtime(draft_items, api=["SELECT", "INSERT"], worker=[])


def create_evidence_refs() -> None:
    evidence_refs = op.create_table(
        "evidence_refs",
        owner_column(),
        id_column(),
        sa.Column("file_id", sa.Uuid, nullable=False),
        sa.Column("job_id", sa.Uuid, nullable=False),
        sa.Column("attempt_id", sa.Uuid, nullable=False),
        sa.Column("draft_item_id", sa.Uuid, nullable=False),
        sa.Column("fragment_id", sa.Uuid, nullable=False),
        sa.Column("fields", ARRAY(sa.Text), nullable=False),
        sa.Column("excerpt", sa.Text, nullable=False),
        sa.UniqueConstraint("owner_id", "id"),
        # One piece of evidence per item and fragment, however often the merge runs.
        sa.UniqueConstraint("owner_id", "draft_item_id", "fragment_id"),
        sa.ForeignKeyConstraint(
            ["owner_id", "file_id"],
            ["portled.stored_files.owner_id", "portled.stored_files.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "job_id"],
            ["portled.import_jobs.owner_id", "portled.import_jobs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "attempt_id"],
            ["portled.import_attempts.owner_id", "portled.import_attempts.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "draft_item_id"],
            ["portled.draft_items.owner_id", "portled.draft_items.id"],
        ),
        sa.ForeignKeyConstraint(
            ["owner_id", "fragment_id"],
            ["portled.document_fragments.owner_id", "portled.document_fragments.id"],
        ),
        sa.CheckConstraint("cardinality(fields) > 0", name="fields"),
        schema="portled",
    )
    enable_owner_rls(evidence_refs)
    grant_runtime(evidence_refs, api=["SELECT", "INSERT"], worker=[])


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table, schema="portled")
    # Dropping a column drops its CHECK.
    op.drop_column("stored_files", "detected_format", schema="portled")
    for name in (*VERSION_COLUMNS, "checkpoint_key", "finished_at", *RECORD_COLUMNS):
        op.drop_column("import_attempts", name, schema="portled")
