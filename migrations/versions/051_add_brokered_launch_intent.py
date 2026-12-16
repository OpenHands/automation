"""Reserve a brokered Git launch intent on Automation runs.

Revision ID: 051
Revises: 050
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "051"
down_revision: str = "050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "automation_runs",
        sa.Column("brokered_launch_intent", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    # Older dispatchers would treat a recorded brokered run as a direct run.
    pending_intent = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM automation_runs "
                "WHERE brokered_launch_intent IS NOT NULL LIMIT 1"
            )
        )
        .first()
    )
    if pending_intent is not None:
        raise RuntimeError("Cannot downgrade with recorded brokered launch intents.")
    op.drop_column("automation_runs", "brokered_launch_intent")
