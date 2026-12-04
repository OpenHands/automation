"""Let an automation reuse one sandbox across its runs.

Revision ID: 045
Revises: 044
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "045"
down_revision: str = "044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # server_default keeps every existing automation on a new sandbox per run.
    # The ORM stores enum member NAMES (native_enum=False), so the default is
    # "NEW", not the API value "new".
    op.add_column(
        "automations",
        sa.Column(
            "sandbox_policy",
            sa.String(length=16),
            nullable=False,
            server_default="NEW",
        ),
    )
    op.add_column(
        "automations",
        sa.Column("reusable_sandbox_id", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "automations",
        sa.Column("reusable_sandbox_run_id", sa.Uuid(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("automations", "reusable_sandbox_run_id")
    op.drop_column("automations", "reusable_sandbox_id")
    op.drop_column("automations", "sandbox_policy")
