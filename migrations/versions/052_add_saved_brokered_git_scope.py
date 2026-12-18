"""Reserve a saved brokered Git scope on Automation definitions.

Revision ID: 052
Revises: 051
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "052"
down_revision: str = "051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "automations",
        sa.Column("brokered_git_scope", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    # An older service would lose the saved requirement and launch directly.
    result = op.get_bind().execute(
        sa.text(
            "SELECT 1 FROM automations WHERE brokered_git_scope IS NOT NULL LIMIT 1"
        )
    )
    if result.first() is not None:
        raise RuntimeError("Cannot downgrade with saved brokered Git scopes.")
    op.drop_column("automations", "brokered_git_scope")
