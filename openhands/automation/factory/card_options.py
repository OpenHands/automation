"""Saved options of each card placement on a factory page.

The layout (``factory_pages``) says which cards are on the page and in what
order. What someone changed about one placement of a card (its window, chart,
headline...) is stored here, one row per placement, so two people changing
different placements never write the same row.

Every write to a factory's page (a layout save, an options write, a spec update
that removes a card) takes ``lock_page_writes`` first. They run one after the
other per factory, so an options write always sees the layout it validates
against and a layout save always sweeps the options it just orphaned.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.auth import AuthenticatedUser, require_permission
from openhands.automation.db import get_session, using_sqlite
from openhands.automation.factory.metrics import (
    _card_by_id,
    _operation_error,
    _stored_metrics,
)
from openhands.automation.models import (
    Factory as FactoryRow,
    FactoryPage as FactoryPageRow,
    FactoryPageCardOptions as OptionsRow,
)
from openhands.automation.outcome_key_registry import unsupported_outcome_key_reason
from openhands.automation.schemas import (
    PLACED_CARD_ID_PATTERN,
    FactoryMetricCardDefaultView,
    OutcomeKeyDefinition,
)


PAGE_ID: Final = "default"
PLATFORM_PREFIX: Final = "platform:"
# Bucket and period sizes, finest first.
_GRAINS: Final = ("hour", "day", "week", "month")

router = APIRouter(prefix="/v1/factories", tags=["Factory page card options"])

_require_view_automations = require_permission("view_automations")
_require_manage_automations = require_permission("manage_automations")

_PlacementId = Annotated[
    str,
    Path(max_length=73, pattern=PLACED_CARD_ID_PATTERN, description="A placement id"),
]


class FactoryCardOptionsPatch(BaseModel):
    """Options to change on one placement.

    ``options`` has the fields of a declaration's ``default_view`` except
    ``size``, which belongs to the layout. A field sent with a value is set. A
    field sent as ``null`` is cleared, so the card falls back to what the
    declaration says. A field left out is not touched.
    """

    model_config = ConfigDict(extra="forbid")

    options: FactoryMetricCardDefaultView

    @field_validator("options")
    @classmethod
    def no_layout_fields(
        cls, value: FactoryMetricCardDefaultView
    ) -> FactoryMetricCardDefaultView:
        if "size" in value.model_fields_set:
            raise ValueError("size is part of the page layout, not a card option")
        return value


class FactoryCardOptionsEntry(BaseModel):
    """One placement's saved options. ``options`` is returned as stored, so a
    setting this release no longer knows does not fail the read."""

    placement_id: str
    card_id: str
    options: dict[str, Any]


class FactoryCardOptionsList(BaseModel):
    options: list[FactoryCardOptionsEntry]


def placement_key(placement: dict[str, Any]) -> str:
    """The identity of a stored placement: its ``placement_id``, else its card."""
    return placement.get("placement_id") or placement["card_id"]


def _declared(factory: FactoryRow) -> set[str]:
    try:
        return set(_card_by_id(_stored_metrics(factory)))
    except ValueError:
        return set()


def options_error(
    factory: FactoryRow, card_id: str, options: dict[str, Any]
) -> str | None:
    """Why ``options`` do not fit the card's outcome key, if they do not.

    The checks of a placement view saved on the layout: ``rate_of`` must fit the
    key, no ``rate`` headline on a level, no ``group_by`` finer than the key's
    period. A platform card has no key. Only the fields set are checked.
    """
    card = _card_by_id(_stored_metrics(factory)).get(card_id)
    if card is None:
        return None
    key = card.query.key
    if unsupported_outcome_key_reason(factory, key) or (
        key not in factory.outcome_key_types
    ):
        return None
    definition = OutcomeKeyDefinition.model_validate(factory.outcome_keys[key])
    if options.get("rate_of") is not None and (
        message := _operation_error(key, definition, options["rate_of"])
    ):
        return message
    if options.get("headline") == "rate" and definition.kind == "level":
        return f"A rate headline does not apply to outcome key {key!r}, a level"
    group_by = options.get("group_by")
    if (
        group_by not in (None, "none")
        and definition.grain is not None
        and _GRAINS.index(group_by) < _GRAINS.index(definition.grain)
    ):
        return (
            f"group_by {group_by} is finer than the {definition.grain} "
            f"periods of outcome key {key!r}"
        )
    return None


async def lock_page_writes(session: AsyncSession, factory_id: uuid.UUID) -> None:
    """Hold the factory's page against other writers until the transaction ends.

    ``FOR NO KEY UPDATE`` on PostgreSQL: it does not block an assignment of an
    automation (``FOR KEY SHARE``), but does block another page writer. SQLite
    has one writer, and a no-op write takes its lock.
    """
    if using_sqlite():
        await session.execute(
            update(FactoryRow)
            .where(FactoryRow.id == factory_id)
            .values(updated_at=FactoryRow.updated_at)
            .execution_options(synchronize_session=False)
        )
    else:
        await session.execute(
            select(FactoryRow.id)
            .where(FactoryRow.id == factory_id)
            .with_for_update(key_share=True)
        )


async def sweep_page_options(
    session: AsyncSession, factory_id: uuid.UUID, cards: list[dict[str, Any]] | None
) -> None:
    """Delete the options of placements a saved layout no longer has.

    Run in the transaction of the layout save. A placement id that now names
    another card loses its options too. ``cards`` of ``None`` is the default
    layout, where a placement is known by its card id.
    """
    rows = (
        await session.scalars(
            select(OptionsRow).where(
                OptionsRow.factory_id == factory_id, OptionsRow.page_id == PAGE_ID
            )
        )
    ).all()
    placed = None if cards is None else {placement_key(p): p["card_id"] for p in cards}
    stale = [
        row.placement_id
        for row in rows
        if (
            row.placement_id != row.card_id
            if placed is None
            else placed.get(row.placement_id) != row.card_id
        )
    ]
    if stale:
        await session.execute(
            delete(OptionsRow)
            .where(
                OptionsRow.factory_id == factory_id,
                OptionsRow.page_id == PAGE_ID,
                OptionsRow.placement_id.in_(stale),
            )
            .execution_options(synchronize_session=False)
        )


async def sweep_removed_cards(session: AsyncSession, factory: FactoryRow) -> None:
    """Delete the options of cards the factory's spec no longer declares.

    Run in the transaction of a spec update, after the new metadata is set. The
    layout keeps a placement of a removed card, as it always has; its options go,
    so a card declared again later starts from its declaration.
    """
    declared = _declared(factory)
    rows = (
        await session.scalars(
            select(OptionsRow).where(OptionsRow.factory_id == factory.id)
        )
    ).all()
    gone = [
        row.placement_id
        for row in rows
        if not row.card_id.startswith(PLATFORM_PREFIX) and row.card_id not in declared
    ]
    if gone:
        await session.execute(
            delete(OptionsRow)
            .where(
                OptionsRow.factory_id == factory.id,
                OptionsRow.placement_id.in_(gone),
            )
            .execution_options(synchronize_session=False)
        )


async def _get_org_factory(
    session: AsyncSession, org_id: uuid.UUID, factory_id: uuid.UUID
) -> FactoryRow:
    factory = await session.get(FactoryRow, factory_id)
    if factory is None or factory.org_id != org_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Factory not found")
    return factory


async def _layout(
    session: AsyncSession, factory_id: uuid.UUID
) -> dict[str, str] | None:
    """Placement id -> card id of the saved layout. ``None``: no layout is saved,
    so the page shows the default one, whose placements are card ids."""
    page = await session.get(
        FactoryPageRow, (factory_id, PAGE_ID), populate_existing=True
    )
    if page is None or page.cards is None:
        return None
    return {placement_key(p): p["card_id"] for p in page.cards}


def _entry(row: OptionsRow) -> FactoryCardOptionsEntry:
    return FactoryCardOptionsEntry(
        placement_id=row.placement_id, card_id=row.card_id, options=row.options
    )


@router.get("/{factory_id}/pages/default/card-options")
async def list_card_options(
    factory_id: uuid.UUID,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FactoryCardOptionsList:
    """The saved options of the page's placements. A placement with none is left
    out. Rows of placements no longer on the layout are never returned."""
    factory = await _get_org_factory(session, user.org_id, factory_id)
    layout = await _layout(session, factory.id)
    rows = (
        await session.scalars(
            select(OptionsRow)
            .where(OptionsRow.factory_id == factory.id, OptionsRow.page_id == PAGE_ID)
            .order_by(OptionsRow.placement_id)
        )
    ).all()
    return FactoryCardOptionsList(
        options=[
            _entry(row)
            for row in rows
            if (
                row.placement_id == row.card_id
                if layout is None
                else layout.get(row.placement_id) == row.card_id
            )
        ]
    )


@router.patch("/{factory_id}/pages/default/card-options/{placement_id}")
async def patch_card_options(
    factory_id: uuid.UUID,
    placement_id: _PlacementId,
    data: FactoryCardOptionsPatch,
    user: AuthenticatedUser = Depends(_require_manage_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FactoryCardOptionsEntry:
    """Change the saved options of one placement.

    Fields sent with a value are set and fields sent as ``null`` are cleared,
    which is how a card goes back to its declaration. A placement left with no
    option has no row. A write of one placement never conflicts with a write of
    another, and two writes of one placement keep each other's fields; the last
    write of one field wins. 404 for a placement that is not on the page, 422 for
    an option the card's outcome key cannot take.
    """
    factory = await _get_org_factory(session, user.org_id, factory_id)
    await lock_page_writes(session, factory.id)
    layout = await _layout(session, factory.id)
    card_id = placement_id if layout is None else layout.get(placement_id)
    declared = _declared(factory)
    if card_id is None or (
        not card_id.startswith(PLATFORM_PREFIX) and card_id not in declared
    ):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "That placement is not on the page"
        )
    # Read the fields directly: the model leaves a None out of its dump, and a
    # None here means "clear this one".
    changes = {
        name: getattr(data.options, name) for name in data.options.model_fields_set
    }
    row = await session.get(
        OptionsRow, (factory.id, PAGE_ID, placement_id), populate_existing=True
    )
    merged = {**(row.options if row else {}), **changes}
    merged = {name: value for name, value in merged.items() if value is not None}
    if message := options_error(factory, card_id, merged):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            [
                {
                    "type": "view_not_supported",
                    "loc": ["body", "options"],
                    "msg": message,
                }
            ],
        )
    if not merged:
        if row is not None:
            await session.delete(row)
    elif row is None:
        row = OptionsRow(
            factory_id=factory.id,
            page_id=PAGE_ID,
            placement_id=placement_id,
            card_id=card_id,
            options=merged,
        )
        session.add(row)
    else:
        row.options = merged
    await session.flush()
    return FactoryCardOptionsEntry(
        placement_id=placement_id, card_id=card_id, options=merged
    )


@router.delete(
    "/{factory_id}/pages/default/card-options/{placement_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def reset_card_options(
    factory_id: uuid.UUID,
    placement_id: _PlacementId,
    user: AuthenticatedUser = Depends(_require_manage_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> None:
    """Reset a placement to its declaration. 204 whether or not it had options."""
    factory = await _get_org_factory(session, user.org_id, factory_id)
    await lock_page_writes(session, factory.id)
    await session.execute(
        delete(OptionsRow)
        .where(
            OptionsRow.factory_id == factory.id,
            OptionsRow.page_id == PAGE_ID,
            OptionsRow.placement_id == placement_id,
        )
        .execution_options(synchronize_session=False)
    )
