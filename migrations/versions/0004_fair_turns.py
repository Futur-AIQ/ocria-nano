"""fair turns between clients

Revision ID: 0004
Revises: 0003
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_ocr_jobs_client_id_started_at", "ocr_jobs", ["client_id", "started_at"])


def downgrade() -> None:
    op.drop_index("ix_ocr_jobs_client_id_started_at", table_name="ocr_jobs")
