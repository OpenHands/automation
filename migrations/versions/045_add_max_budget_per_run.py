"""Add an optional per-run LLM cost cap to automations and snapshot it on runs.

Revision ID: 045
Revises: 044
Create Date: 2026-12-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "045"
down_revision: str = "044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Nullable with no default: every existing automation and run stays uncapped.
    op.add_column(
        "automations", sa.Column("max_budget_per_run", sa.Float(), nullable=True)
    )
    op.add_column(
        "automation_runs", sa.Column("max_budget_per_run", sa.Float(), nullable=True)
    )


def downgrade() -> None:
    with op.batch_alter_table("automation_runs") as batch:
        batch.drop_column("max_budget_per_run")
    with op.batch_alter_table("automations") as batch:
        batch.drop_column("max_budget_per_run")
