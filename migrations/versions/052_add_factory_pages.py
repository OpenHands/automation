"""Add the saved layout of a factory's pages.

Revision ID: 052
Revises: 051
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "052"
down_revision: str = "051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "factory_pages",
        sa.Column("factory_id", sa.Uuid(), nullable=False),
        sa.Column("page_id", sa.String(50), nullable=False),
        sa.Column("cards", sa.JSON(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("factory_id", "page_id"),
        sa.ForeignKeyConstraint(["factory_id"], ["factories.id"], ondelete="CASCADE"),
    )


def downgrade() -> None:
    op.drop_table("factory_pages")
