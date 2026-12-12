"""Record that a run's sandbox is shared with other conversations.

- automation_runs.sandbox_shared is true for a run whose Agent Profile asks
  for a new workspace in an existing sandbox. The service never deletes or
  pauses such a sandbox for the run. Other runs, and existing rows, stay null.

Revision ID: 045
Revises: 044
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "045"
down_revision: str = "044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "automation_runs",
        sa.Column("sandbox_shared", sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("automation_runs") as batch:
        batch.drop_column("sandbox_shared")
