"""job processing

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    time = sa.DateTime(timezone=True)
    op.add_column(
        "ocr_jobs", sa.Column("available_at", time, server_default=sa.func.now(), nullable=False)
    )
    op.add_column("ocr_jobs", sa.Column("warnings", postgresql.JSONB(), nullable=True))
    op.add_column("ocr_jobs", sa.Column("upload_deleted_at", time, nullable=True))
    op.create_index(
        "ix_ocr_jobs_completed_at",
        "ocr_jobs",
        ["completed_at"],
        postgresql_where=sa.text("files_deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_ocr_jobs_completed_at", table_name="ocr_jobs")
    op.drop_column("ocr_jobs", "upload_deleted_at")
    op.drop_column("ocr_jobs", "warnings")
    op.drop_column("ocr_jobs", "available_at")
