"""Record successful credential retirement for brokered runs."""

import sqlalchemy as sa
from alembic import op


revision = "053"
down_revision = "052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "automation_runs",
        sa.Column(
            "brokered_credentials_retired_at", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "automation_runs",
        sa.Column(
            "brokered_credentials_retry_at", sa.DateTime(timezone=True), nullable=True
        ),
    )


def downgrade() -> None:
    op.drop_column("automation_runs", "brokered_credentials_retry_at")
    op.drop_column("automation_runs", "brokered_credentials_retired_at")
