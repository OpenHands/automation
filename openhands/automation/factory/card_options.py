"""Saved options of each card placement on a factory page.

The layout (``factory_pages``) says which cards are on the page, in what order
and at what size. What someone changed about one placement of a card (its title,
footer, window, chart, headline...) is stored here, one row per placement, so
two people changing different placements never write the same row.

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
    MetricCardDefaultView,
    _stored_cards,
    saved_view_error,
)
from openhands.automation.factory.page_options import (
    PAGE_ID,
    placed_options,
    placement_key,
    saved_layout,
)
from openhands.automation.models import (
    Factory as FactoryRow,
    FactoryPageCardOptions as OptionsRow,
)
from openhands.automation.schemas import (
    PLACED_CARD_ID_PATTERN,
    FactoryPagePlacementView,
    FactoryUnreadableMetricCard,
)


PLATFORM_PREFIX: Final = "platform:"
# Canvas draws these from its own fixtures. The service stores their placements
# and options and knows nothing else about them.
SAMPLE_PREFIX: Final = "sample:"
_OPAQUE_PREFIXES: Final = (PLATFORM_PREFIX, SAMPLE_PREFIX)

router = APIRouter(prefix="/v1/factories", tags=["Factory page card options"])

_require_view_automations = require_permission("view_automations")
_require_manage_automations = require_permission("manage_automations")

_PlacementId = Annotated[
    str,
    Path(max_length=73, pattern=PLACED_CARD_ID_PATTERN, description="A placement id"),
]


class FactoryCardOptionsPatch(BaseModel):
    """Options to change on one placement.

    ``options`` has the fields of a placement's ``view`` except ``size``, which
    belongs to the layout: a declaration's ``default_view`` fields, ``title`` and
    ``footer``. A field sent with a value is set. A field sent as ``null`` is
    cleared, so the card falls back to what the declaration says. A field left
    out is not touched.
    """

    model_config = ConfigDict(extra="forbid")

    options: FactoryPagePlacementView

    @field_validator("options")
    @classmethod
    def no_layout_fields(
        cls, value: FactoryPagePlacementView
    ) -> FactoryPagePlacementView:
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


# Canvas's built-in cards, in the order it draws them on a page nobody arranged
# when the factory declares no card (`BUILTIN_CARDS` in Canvas's factory-cards.ts).
PLATFORM_CARD_IDS: Final = (
    "platform:runs",
    "platform:completed",
    "platform:failed",
    "platform:success-rate",
    "platform:runs-per-day",
)


def _draws_as_table(definition: Any) -> bool:
    return (
        isinstance(definition, dict)
        and definition.get("type") == "json"
        and definition.get("shape") == "table.v1"
    )


def default_layout(
    factory: FactoryRow, options: dict[str, OptionsRow]
) -> list[dict[str, Any]]:
    """The placements of a page nobody arranged, as Canvas draws it: every
    declared card it can draw, in declared order, else the built-in cards. A
    card-id placement that has options and is not in that list is added at the
    end, so every saved option has its placement."""
    keys = factory.outcome_keys or {}
    ids = [
        card.id
        for card in _stored_cards(factory)
        # A card that does not load keeps its place, where it shows its error.
        if isinstance(card, FactoryUnreadableMetricCard)
        or card.type != "table"
        or _draws_as_table(keys.get(card.query.key))
    ] or list(PLATFORM_CARD_IDS)
    placeable = placeable_on_default_page(factory)
    ids += [p for p in options if p not in ids and p in placeable]
    return [{"card_id": card_id, "view": {}} for card_id in ids]


def _declared(factory: FactoryRow) -> set[str]:
    """Every card id the factory declares, including cards that do not load,
    so their saved options are kept."""
    return {card.id for card in _stored_cards(factory)}


def placeable_on_default_page(factory: FactoryRow) -> set[str]:
    """The placement ids a page nobody arranged can have: a declared card or one
    of the platform cards. Its placements are card ids, so this also holds every
    placement of the default layout. Anything else, such as ``platform:runs-2``,
    is not a card."""
    return _declared(factory) | set(PLATFORM_CARD_IDS)


async def page_options(
    session: AsyncSession, factory: FactoryRow, cards: list[dict[str, Any]] | None
) -> dict[str, OptionsRow]:
    """``placed_options``, and on a page nobody arranged only the rows of
    placements it can have, so a row stored for a made-up id is never shown."""
    options = await placed_options(session, factory.id, cards)
    if cards is not None:
        return options
    placeable = placeable_on_default_page(factory)
    return {key: row for key, row in options.items() if key in placeable}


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
    session: AsyncSession, factory: FactoryRow, cards: list[dict[str, Any]] | None
) -> None:
    """Delete the options of placements a saved layout no longer has.

    Run in the transaction of the layout save. A placement id that now names
    another card loses its options too. ``cards`` of ``None`` is the default
    layout, where a placement is known by its card id and only a card the page
    can have keeps its options.
    """
    rows = (
        await session.scalars(
            select(OptionsRow).where(
                OptionsRow.factory_id == factory.id, OptionsRow.page_id == PAGE_ID
            )
        )
    ).all()
    kept = await page_options(session, factory, cards)
    for row in rows:
        if row.placement_id not in kept:
            # Through the session, so a row written again for the same placement
            # later in this transaction is a new one, not a stale identity.
            await session.delete(row)
    await session.flush()


def _has_declaration(factory: FactoryRow, card_id: str) -> bool:
    return card_id.startswith(_OPAQUE_PREFIXES) or card_id in _declared(factory)


async def save_sent_options(
    session: AsyncSession,
    factory: FactoryRow,
    sent: dict[str, tuple[str, dict[str, Any]]],
) -> None:
    """Save the option fields a layout save sent in ``view``.

    ``sent`` is ``{placement id: (card id, options)}`` for each placement that
    sent any; the layout save has already checked them. A field sent with a value
    is set and one sent as ``None`` is cleared, as a ``PATCH`` does. One left out
    keeps its saved value, since older clients send only ``size``. Run after the
    layout is written and swept, so a placement id that now names another card
    starts from nothing. A card the factory does not declare (and that is not a
    platform card) saves nothing, as a ``PATCH`` for it is a 404: its options
    would come back if the card were declared again.
    """
    factory_id = factory.id
    sent = {
        placement_id: value
        for placement_id, value in sent.items()
        if _has_declaration(factory, value[0])
    }
    if not sent:
        return
    rows = {
        row.placement_id: row
        for row in (
            await session.scalars(
                select(OptionsRow).where(
                    OptionsRow.factory_id == factory_id,
                    OptionsRow.page_id == PAGE_ID,
                    OptionsRow.placement_id.in_(sent),
                )
            )
        ).all()
    }
    for placement_id, (card_id, options) in sent.items():
        row = rows.get(placement_id)
        merged = {**(row.options if row else {}), **options}
        merged = {name: value for name, value in merged.items() if value is not None}
        if row is not None and not merged:
            await session.delete(row)
        elif row is not None:
            row.options = merged
        elif merged:
            session.add(
                OptionsRow(
                    factory_id=factory_id,
                    page_id=PAGE_ID,
                    placement_id=placement_id,
                    card_id=card_id,
                    options=merged,
                )
            )
    await session.flush()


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
        if not row.card_id.startswith(_OPAQUE_PREFIXES) and row.card_id not in declared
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
    cards = await saved_layout(session, factory_id)
    return None if cards is None else {placement_key(p): p["card_id"] for p in cards}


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
    options = await page_options(
        session, factory, await saved_layout(session, factory.id)
    )
    return FactoryCardOptionsList(options=[_entry(row) for row in options.values()])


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
    await session.refresh(factory)
    layout = await _layout(session, factory.id)
    if layout is None:
        card_id = (
            placement_id if placement_id in placeable_on_default_page(factory) else None
        )
    else:
        card_id = layout.get(placement_id)
    if card_id is None or not _has_declaration(factory, card_id):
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
    if message := saved_view_error(
        factory, card_id, MetricCardDefaultView.from_placement_view(merged)
    ):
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
    """Reset a placement to its declaration. 204 whether or not it had options,
    and for a placement id the page cannot have: that is how a row stored for
    one before the page checked ids is removed."""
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
