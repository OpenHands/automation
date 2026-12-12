"""Add outcome stream names.

Revision ID: 046
Revises: 045
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "046"
down_revision: str = "045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OUTCOMES = "automation_outcome_values"
AUTOMATIONS = "automations"
STREAM_CHECK = (
    "stream_name IS NULL OR (length(stream_name) BETWEEN 1 AND 50 AND "
    "stream_name NOT LIKE '-%' AND stream_name NOT LIKE '%-' AND "
    "stream_name NOT LIKE '%--%' AND "
    "trim(stream_name, 'abcdefghijklmnopqrstuvwxyz0123456789-') = '')"
)


def upgrade() -> None:
    op.add_column(
        AUTOMATIONS, sa.Column("outcome_stream_name", sa.String(50), nullable=True)
    )
    op.add_column(OUTCOMES, sa.Column("stream_name", sa.String(50), nullable=True))
    with op.batch_alter_table(OUTCOMES) as batch:
        batch.create_check_constraint("outcome_stream_name", STREAM_CHECK)
    op.create_index(
        "ix_outcomes_factory_key_stream_created",
        OUTCOMES,
        ["factory_id", "key", "stream_name", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_outcomes_factory_key_stream_created", table_name=OUTCOMES)
    with op.batch_alter_table(OUTCOMES) as batch:
        batch.drop_constraint("outcome_stream_name", type_="check")
        batch.drop_column("stream_name")
    op.drop_column(AUTOMATIONS, "outcome_stream_name")
