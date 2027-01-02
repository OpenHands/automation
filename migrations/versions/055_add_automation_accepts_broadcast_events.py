"""Mark which automations receive events sent to every organization.

Revision ID: 055
Revises: 054
Create Date: 2027-01-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "055"
down_revision: str = "054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # server_default keeps broadcast events away from every existing
    # automation, so upgrading starts none of them. The model turns it on for
    # an automation created from now on.
    op.add_column(
        "automations",
        sa.Column(
            "accepts_broadcast_events",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("automations", "accepts_broadcast_events")
