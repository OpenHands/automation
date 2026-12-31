"""Mark the automation changes that still have to reach the Audit Log.

- automation_change_events.audit_pending is true for a change the enterprise
  Audit Log does not have yet. The forwarder sends those rows and clears the
  flag. Existing rows stay false: changes from before this migration are not
  sent.

Revision ID: 051
Revises: 050
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "051"
down_revision: str = "050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "automation_change_events",
        sa.Column(
            "audit_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    # Partial on PostgreSQL: a row is pending only until the Audit Log has it.
    op.create_index(
        "ix_automation_change_events_audit_pending",
        "automation_change_events",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("audit_pending"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_automation_change_events_audit_pending",
        table_name="automation_change_events",
    )
    with op.batch_alter_table("automation_change_events") as batch:
        batch.drop_column("audit_pending")
