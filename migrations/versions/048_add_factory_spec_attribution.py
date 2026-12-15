"""Add factory spec attribution.

Revision ID: 048
Revises: 047
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "048"
down_revision: str = "047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "factories", sa.Column("spec_identifier", sa.String(255), nullable=True)
    )
    op.add_column("factories", sa.Column("spec_metadata", sa.JSON(), nullable=True))
    op.create_index(
        "ix_factories_spec_identifier",
        "factories",
        ["org_id", "spec_identifier"],
        unique=True,
    )
    with op.batch_alter_table("automations") as batch:
        batch.add_column(
            sa.Column("factory_spec_automation_key", sa.String(100), nullable=True)
        )
        batch.add_column(sa.Column("factory_spec_metadata", sa.JSON(), nullable=True))
        batch.create_index(
            "ix_automations_factory_spec_automation_key",
            ["factory_id", "factory_spec_automation_key"],
        )


def downgrade() -> None:
    with op.batch_alter_table("automations") as batch:
        batch.drop_index("ix_automations_factory_spec_automation_key")
        batch.drop_column("factory_spec_metadata")
        batch.drop_column("factory_spec_automation_key")
    op.drop_index("ix_factories_spec_identifier", table_name="factories")
    op.drop_column("factories", "spec_metadata")
    op.drop_column("factories", "spec_identifier")
