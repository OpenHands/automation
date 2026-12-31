"""Add concurrency pools: shared caps on concurrent automation runs.

Revision ID: 055
Revises: 054
Create Date: 2026-12-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "055"
down_revision: str = "054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _is_sqlite() -> bool:
    return op.get_bind().dialect.name == "sqlite"


def upgrade() -> None:
    op.create_table(
        "concurrency_pools",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("max_concurrent_runs", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "max_concurrent_runs > 0",
            name="ck_concurrency_pools_max_concurrent_runs_positive",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("org_id", "name", name="uq_concurrency_pools_org_name"),
    )
    # SQLite cannot add a named foreign key with ALTER TABLE; the inline
    # reference avoids rebuilding automations and its cascading children.
    if _is_sqlite():
        op.execute(
            "ALTER TABLE automations ADD COLUMN concurrency_pool_id CHAR(32) "
            "REFERENCES concurrency_pools (id) ON DELETE SET NULL"
        )
    else:
        op.add_column(
            "automations",
            sa.Column("concurrency_pool_id", sa.Uuid(), nullable=True),
        )
        op.create_foreign_key(
            "fk_automations_concurrency_pool_id",
            "automations",
            "concurrency_pools",
            ["concurrency_pool_id"],
            ["id"],
            ondelete="SET NULL",
        )
    op.create_index(
        "ix_automations_concurrency_pool_id",
        "automations",
        ["concurrency_pool_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_automations_concurrency_pool_id", table_name="automations")
    if not _is_sqlite():
        op.drop_constraint(
            "fk_automations_concurrency_pool_id", "automations", type_="foreignkey"
        )
    op.drop_column("automations", "concurrency_pool_id")
    op.drop_table("concurrency_pools")