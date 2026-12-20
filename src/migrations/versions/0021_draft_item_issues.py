"""The issues of each draft item: the API's checks and the extractor's, each with
its source (docs/data-model.md#imports, docs/import-pipeline.md#validation-checks).

Items written before this revision were never checked, and get none. Every
completion writes its items' issues itself: no default leaves an item looking
clear.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-20 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0021"
down_revision: str | Sequence[str] | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "draft_items",
        sa.Column(
            "issues", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        schema="portled",
    )
    op.alter_column("draft_items", "issues", server_default=None, schema="portled")
    op.create_check_constraint(
        "issues", "draft_items", "jsonb_typeof(issues) = 'array'", schema="portled"
    )


def downgrade() -> None:
    # Dropping the column drops its CHECK.
    op.drop_column("draft_items", "issues", schema="portled")
