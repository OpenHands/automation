"""Add event_key_header to custom_webhooks.

Optional HTTP header naming the event type, for providers that send it only as
a header (Bitbucket Cloud's X-Event-Key). Nullable with no server default:
existing rows keep reading the key from the payload with event_key_expr.

Revision ID: 055
Revises: 054
Create Date: 2026-12-24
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
    op.add_column(
        "custom_webhooks",
        sa.Column("event_key_header", sa.String(length=100), nullable=True),
    )

    if _is_sqlite():
        return

    op.execute(
        "COMMENT ON COLUMN custom_webhooks.event_key_header IS "
        "'HTTP header naming the event type (e.g. X-Event-Key), read instead of "
        "event_key_expr. NULL means the event type is in the payload.'"
    )


def downgrade() -> None:
    op.drop_column("custom_webhooks", "event_key_header")
