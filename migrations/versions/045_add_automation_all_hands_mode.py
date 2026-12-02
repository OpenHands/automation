"""Let members follow up on the conversations of a service account automation.

Revision ID: 045
Revises: 044
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "045"
down_revision: str = "044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # server_default keeps every existing automation's conversations read-only
    # for the other members of its organization.
    op.add_column(
        "automations",
        sa.Column(
            "all_hands_mode",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("automations", "all_hands_mode")
