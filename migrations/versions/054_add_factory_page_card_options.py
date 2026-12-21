"""Add the saved options of each card placement on a factory page.

Revision ID: 054
Revises: 053
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "054"
down_revision: str = "053"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "factory_page_card_options",
        sa.Column("factory_id", sa.Uuid(), nullable=False),
        sa.Column("page_id", sa.String(50), nullable=False),
        sa.Column("placement_id", sa.String(73), nullable=False),
        sa.Column("card_id", sa.String(73), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("factory_id", "page_id", "placement_id"),
        sa.ForeignKeyConstraint(["factory_id"], ["factories.id"], ondelete="CASCADE"),
    )


def downgrade() -> None:
    op.drop_table("factory_page_card_options")
