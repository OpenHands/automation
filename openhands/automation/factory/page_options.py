"""Reading a factory page's layout together with its placements' saved options.

The layout (``factory_pages.cards``) holds which placements are on the page, in
what order, at what size. Every other field of a placement's ``view`` is an
option, saved per placement in ``factory_page_card_options``.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.models import (
    FactoryPage as FactoryPageRow,
    FactoryPageCardOptions as OptionsRow,
)
from openhands.automation.schemas import (
    PLACEMENT_OPTION_FIELDS,
    FactoryPagePlacementView,
)


PAGE_ID: Final = "default"


def placement_key(placement: dict[str, Any]) -> str:
    """The identity of a stored placement: its ``placement_id``, else its card."""
    return placement.get("placement_id") or placement["card_id"]


def layout_placement(placement: dict[str, Any]) -> dict[str, Any]:
    """A placement as the layout stores it: its view keeps only layout fields."""
    view = {
        name: value
        for name, value in (placement.get("view") or {}).items()
        if name not in PLACEMENT_OPTION_FIELDS
    }
    return {**placement, "view": view}


def sent_options(view: FactoryPagePlacementView) -> dict[str, Any]:
    """The option fields a layout save sent for one placement. ``None`` is a
    field sent as ``null``; a field left out is not in the result."""
    return {
        name: getattr(view, name)
        for name in view.model_fields_set
        if name in PLACEMENT_OPTION_FIELDS
    }


async def saved_layout(
    session: AsyncSession, factory_id: uuid.UUID
) -> list[dict[str, Any]] | None:
    """The saved placements. ``None``: the page shows the default layout."""
    page = await session.get(
        FactoryPageRow, (factory_id, PAGE_ID), populate_existing=True
    )
    return None if page is None else page.cards


async def placed_options(
    session: AsyncSession, factory_id: uuid.UUID, cards: list[dict[str, Any]] | None
) -> dict[str, OptionsRow]:
    """Placement id -> saved options, for the placements on the page only.

    A row is on the page when its placement is on the layout with the same card.
    ``cards`` of ``None`` is the default layout, whose placements are card ids.
    """
    rows = (
        await session.scalars(
            select(OptionsRow)
            .where(OptionsRow.factory_id == factory_id, OptionsRow.page_id == PAGE_ID)
            .order_by(OptionsRow.placement_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    placed = None if cards is None else {placement_key(p): p["card_id"] for p in cards}
    return {
        row.placement_id: row
        for row in rows
        if (
            row.placement_id == row.card_id
            if placed is None
            else placed.get(row.placement_id) == row.card_id
        )
    }


def with_options(
    cards: list[dict[str, Any]] | None, options: dict[str, OptionsRow]
) -> list[dict[str, Any]] | None:
    """The layout with each placement's saved options merged into its ``view``,
    for clients that read options from the layout (Canvas 1.58.0 and earlier)."""
    if cards is None:
        return None
    merged = []
    for placement in cards:
        row = options.get(placement_key(placement))
        if row is None:
            merged.append(placement)
        else:
            view = {**(placement.get("view") or {}), **row.options}
            merged.append({**placement, "view": view})
    return merged
