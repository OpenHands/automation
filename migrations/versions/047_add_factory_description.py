"""Add an optional factory markdown description.

Revision ID: 047
Revises: 046
Create Date: 2026-12-12
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy import Column, Text


revision: str = "047"
down_revision: str = "046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("factories", Column("description", Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("factories", "description")
