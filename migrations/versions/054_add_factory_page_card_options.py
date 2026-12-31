"""Add the saved options of each card placement on a factory page.

Up to 053 a placement's options (``title``, ``footer``, ``window``...) were
saved in its ``view`` in ``factory_pages.cards``. The upgrade moves them into
``factory_page_card_options``, one row per placement, and leaves only ``size``
in the layout. The downgrade writes them back into the layout's ``view`` and
drops the table, keeping only what 2.2.0's ``FactoryPagePlacementView`` takes.

The rules below are frozen copies of the 2.2.0 schema, not imports: the
application's models may change after this migration.

Revision ID: 054
Revises: 053
Create Date: 2026-12-21
"""

import logging
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op


revision: str = "054"
down_revision: str = "053"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Under the service logger, which has a handler both in the service and under the
# alembic CLI; alembic's own loggers have none there.
logger = logging.getLogger("automation.migrations.054")

# The fields of 2.2.0's FactoryPagePlacementView other than `size`, and the
# values it accepts for each.
_CHOICES: dict[str, frozenset[str]] = {
    "chart": frozenset({"none", "sparkline"}),
    "window": frozenset({"24h", "7d", "30d", "all"}),
    "group_by": frozenset({"none", "hour", "day", "week"}),
    "headline": frozenset({"window_total", "rate", "last"}),
    "per": frozenset({"hour", "day", "week"}),
    "rate_of": frozenset(
        {"sum", "count", "avg", "min", "max", "last", "count_true", "count_false"}
    ),
    "compare": frozenset({"previous_window"}),
    "footer": frozenset({"count", "total", "as_of", "none"}),
}
OPTION_FIELDS = frozenset({*_CHOICES, "title", "max_rows"})
MAX_TITLE_LENGTH = 80
MAX_TABLE_ROWS = 20
# Canvas's built-in cards, drawn on a page nobody arranged when the factory
# declares no card.
PLATFORM_CARD_IDS = (
    "platform:runs",
    "platform:completed",
    "platform:failed",
    "platform:success-rate",
    "platform:runs-per-day",
)

factories = sa.table(
    "factories",
    sa.column("id", sa.Uuid()),
    sa.column("spec_metadata", sa.JSON()),
    sa.column("outcome_keys", sa.JSON()),
)
pages = sa.table(
    "factory_pages",
    sa.column("factory_id", sa.Uuid()),
    sa.column("page_id", sa.String()),
    sa.column("cards", sa.JSON(none_as_null=True)),
    sa.column("version", sa.Integer()),
)
options_table = sa.table(
    "factory_page_card_options",
    sa.column("factory_id", sa.Uuid()),
    sa.column("page_id", sa.String()),
    sa.column("placement_id", sa.String()),
    sa.column("card_id", sa.String()),
    sa.column("options", sa.JSON()),
)


def _key(placement: Any) -> str | None:
    """A placement's ``placement_id``, else its ``card_id``; ``None`` for a
    placement 2.2.0 could not have written."""
    if not isinstance(placement, dict) or not isinstance(placement.get("card_id"), str):
        return None
    key = placement.get("placement_id") or placement.get("card_id")
    return key if isinstance(key, str) and key else None


def upgrade() -> None:
    op.create_table(
        "factory_page_card_options",
        sa.Column("factory_id", sa.Uuid(), nullable=False),
        sa.Column("page_id", sa.String(50), nullable=False),
        sa.Column("placement_id", sa.String(73), nullable=False),
        sa.Column("card_id", sa.String(73), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("factory_id", "page_id", "placement_id"),
        sa.ForeignKeyConstraint(["factory_id"], ["factories.id"], ondelete="CASCADE"),
    )
    _move_options_out_of_layouts()


def _move_options_out_of_layouts() -> None:
    connection = op.get_bind()
    rows = connection.execute(
        sa.select(pages.c.factory_id, pages.c.page_id, pages.c.cards)
    ).all()
    for factory_id, page_id, cards in rows:
        if not isinstance(cards, list):
            continue
        layout: list[Any] = []
        moved: dict[str, dict[str, Any]] = {}
        for placement in cards:
            key = _key(placement)
            view = placement.get("view") if isinstance(placement, dict) else None
            if not isinstance(view, dict):
                view = {}
            options = {
                name: value
                for name, value in view.items()
                if name in OPTION_FIELDS and value is not None
            }
            if not options:
                layout.append(placement)
                continue
            if key is None or key in moved:
                # 2.2.0 refuses such a layout, so this row was not written by it.
                logger.warning(
                    "Left the options of placement %r on page %s/%s in the "
                    "layout: it has no id or repeats one",
                    key,
                    factory_id,
                    page_id,
                )
                layout.append(placement)
                continue
            moved[key] = {"card_id": placement["card_id"], "options": options}
            kept = {name: v for name, v in view.items() if name not in OPTION_FIELDS}
            layout.append({**placement, "view": kept})
        if not moved:
            continue
        connection.execute(
            sa.insert(options_table),
            [
                {
                    "factory_id": factory_id,
                    "page_id": page_id,
                    "placement_id": key,
                    "card_id": item["card_id"],
                    "options": item["options"],
                }
                for key, item in moved.items()
            ],
        )
        connection.execute(
            sa.update(pages)
            .where(pages.c.factory_id == factory_id, pages.c.page_id == page_id)
            .values(cards=layout)
        )


def downgrade() -> None:
    _write_options_back_into_layouts()
    op.drop_table("factory_page_card_options")


def _valid_for_2_2_0(name: str, value: Any) -> Any:
    """The value 2.2.0 stores for an option, or ``None`` if it would refuse it."""
    if name in _CHOICES:
        return value if isinstance(value, str) and value in _CHOICES[name] else None
    if name == "title":
        if not isinstance(value, str):
            return None
        title = value.strip()
        return title if 1 <= len(title) <= MAX_TITLE_LENGTH else None
    if name == "max_rows":
        valid = (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 1 <= value <= MAX_TABLE_ROWS
        )
        return value if valid else None
    return None


def _declared_cards(spec_metadata: Any) -> list[dict[str, Any]]:
    metadata = spec_metadata if isinstance(spec_metadata, dict) else {}
    metrics = metadata.get("metrics")
    if not isinstance(metrics, dict):
        manifest = metadata.get("manifest")
        metrics = manifest.get("metrics") if isinstance(manifest, dict) else None
    cards = metrics.get("cards") if isinstance(metrics, dict) else None
    if not isinstance(cards, list):
        return []
    return [
        card
        for card in cards
        if isinstance(card, dict) and isinstance(card.get("id"), str)
    ]


def _default_card_ids(spec_metadata: Any, outcome_keys: Any) -> list[str]:
    """The cards Canvas draws on a page nobody arranged."""
    keys = outcome_keys if isinstance(outcome_keys, dict) else {}
    ids = []
    for card in _declared_cards(spec_metadata):
        if card.get("type") == "table":
            query = card.get("query")
            key = query.get("key") if isinstance(query, dict) else None
            definition = keys.get(key) if isinstance(key, str) else None
            if not isinstance(definition, dict):
                continue
            if (definition.get("type"), definition.get("shape")) != (
                "json",
                "table.v1",
            ):
                continue
        ids.append(card["id"])
    return ids or list(PLATFORM_CARD_IDS)


def _write_options_back_into_layouts() -> None:
    connection = op.get_bind()
    saved: dict[tuple[Any, str], dict[str, tuple[str, dict[str, Any]]]] = {}
    for factory_id, page_id, placement_id, card_id, options in connection.execute(
        sa.select(
            options_table.c.factory_id,
            options_table.c.page_id,
            options_table.c.placement_id,
            options_table.c.card_id,
            options_table.c.options,
        ).order_by(options_table.c.placement_id)
    ):
        saved.setdefault((factory_id, page_id), {})[placement_id] = (
            card_id,
            options if isinstance(options, dict) else {},
        )
    for (factory_id, page_id), placements in saved.items():
        row = connection.execute(
            sa.select(pages.c.cards, pages.c.version).where(
                pages.c.factory_id == factory_id, pages.c.page_id == page_id
            )
        ).first()
        cards = row.cards if row is not None else None
        if not isinstance(cards, list):
            # Options of a page with the default layout, whose placements are
            # card ids: store that layout so they have somewhere to go.
            factory = connection.execute(
                sa.select(factories.c.spec_metadata, factories.c.outcome_keys).where(
                    factories.c.id == factory_id
                )
            ).first()
            ids = _default_card_ids(
                factory.spec_metadata if factory else None,
                factory.outcome_keys if factory else None,
            )
            # Only a card the page can have: a made-up id (`platform:runs-2`)
            # stored by an earlier build is not a card, and is dropped below.
            placeable = {
                *PLATFORM_CARD_IDS,
                *(
                    card["id"]
                    for card in _declared_cards(
                        factory.spec_metadata if factory else None
                    )
                ),
            }
            ids += [
                key
                for key, (card_id, _options) in placements.items()
                if key == card_id and key not in ids and key in placeable
            ]
            cards = [{"card_id": card_id, "view": {}} for card_id in ids]
        layout = []
        placed = set()
        for placement in cards:
            key = _key(placement)
            item = placements.get(key) if key is not None else None
            if item is None or item[0] != placement.get("card_id") or key in placed:
                layout.append(placement)
                continue
            placed.add(key)
            view = dict(placement.get("view") or {})
            for name, value in item[1].items():
                kept = _valid_for_2_2_0(name, value)
                if kept is None:
                    logger.warning(
                        "Dropped option %s=%r of placement %r on page %s/%s: "
                        "2.2.0 does not accept it",
                        name,
                        value,
                        key,
                        factory_id,
                        page_id,
                    )
                    continue
                view[name] = kept
            layout.append({**placement, "view": view})
        for key in sorted(set(placements) - placed):
            logger.warning(
                "Dropped the options of placement %r on page %s/%s: it is not "
                "on the page's layout",
                key,
                factory_id,
                page_id,
            )
        if row is None:
            connection.execute(
                sa.insert(pages).values(
                    factory_id=factory_id, page_id=page_id, cards=layout, version=1
                )
            )
        else:
            connection.execute(
                sa.update(pages)
                .where(pages.c.factory_id == factory_id, pages.c.page_id == page_id)
                # A new version, so an edit started before the downgrade cannot
                # save over the options it did not see.
                .values(cards=layout, version=row.version + 1)
            )
