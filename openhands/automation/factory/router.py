"""FastAPI router for factories: named groups that automations can belong to.

An automation joins a factory when it is created (``factory_id`` on the create
endpoints) or through ``PATCH /v1/{automation_id}``; this router manages the
factories themselves.
"""

import uuid
from typing import Any, Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.auth import (
    AuthenticatedUser,
    get_http_client,
    require_permission,
)
from openhands.automation.db import get_session, using_sqlite
from openhands.automation.factory.card_options import (
    default_layout,
    lock_page_writes,
    page_options,
    save_sent_options,
    sweep_page_options,
)
from openhands.automation.factory.metrics import MetricCardDefaultView, saved_view_error
from openhands.automation.factory.page_options import (
    layout_placement,
    sent_options,
    with_options,
)
from openhands.automation.factory.spec_protection import (
    assert_direct_automation_edit_allowed,
    assert_direct_factory_edit_allowed,
)
from openhands.automation.models import (
    Automation,
    AutomationOutcomeValue,
    Factory as FactoryRow,
    FactoryPage as FactoryPageRow,
)
from openhands.automation.outcome_key_registry import OutcomeKeys
from openhands.automation.outcome_values import (
    CURRENT_OUTCOME_CONTRACT,
    MAX_OUTCOME_KEYS,
    validate_outcome_key,
)
from openhands.automation.schemas import (
    Factory,
    FactoryCreate,
    FactoryListResponse,
    FactoryPage,
    FactoryPageUpdate,
    FactoryUpdate,
    OutcomeKeyDefinition,
)
from openhands.automation.utils.enterprise_client import notify_factory_deleted


router = APIRouter(prefix="/v1/factories", tags=["Factories"])

_require_view_automations = require_permission("view_automations")
_require_manage_automations = require_permission("manage_automations")


def _live_automation_count():
    """Count of live automations, correlated to the outer FactoryRow."""
    return (
        select(func.count(Automation.id))
        .where(Automation.factory_id == FactoryRow.id, Automation.deleted_at.is_(None))
        .scalar_subquery()
    )


async def _count_live(session: AsyncSession, factory_id: uuid.UUID) -> int:
    return (
        await session.scalar(
            select(func.count(Automation.id)).where(
                Automation.factory_id == factory_id, Automation.deleted_at.is_(None)
            )
        )
        or 0
    )


async def get_org_factory(
    session: AsyncSession,
    org_id: uuid.UUID,
    factory_id: uuid.UUID,
    *,
    lock: Literal["update", "key_share"] | None = None,
) -> FactoryRow:
    """Fetch a factory of the caller's org by id, or raise 404.

    ``lock`` takes a row lock on PostgreSQL: ``"update"`` for a delete,
    ``"key_share"`` for an assignment. They conflict with each other, but
    ``"key_share"`` does not block a rename.
    """
    query = select(FactoryRow).where(
        FactoryRow.org_id == org_id, FactoryRow.id == factory_id
    )
    if lock == "update" and not using_sqlite():
        query = query.with_for_update()
    elif lock == "key_share" and not using_sqlite():
        query = query.with_for_update(read=True, key_share=True)
    factory = (await session.execute(query)).scalars().first()
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Factory not found"
        )
    return factory


async def factory_outcome_key_in_use(
    session: AsyncSession, factory_id: uuid.UUID, key: str
) -> bool:
    has_values = await session.scalar(
        select(
            exists().where(
                AutomationOutcomeValue.factory_id == factory_id,
                AutomationOutcomeValue.key == key,
            )
        )
    )
    if has_values:
        return True
    parser_rows = await session.scalars(
        select(Automation.outcome_parsers).where(
            Automation.factory_id == factory_id,
            Automation.outcome_parsers.is_not(None),
        )
    )
    return any(
        any(parser.get("key") == key for parser in (parsers or []))
        for parsers in parser_rows
    )


def _outcome_keys(factory: FactoryRow) -> dict[str, dict[str, Any]]:
    return dict(factory.outcome_keys or {})


def _stored_definition(definition: OutcomeKeyDefinition) -> dict[str, Any]:
    """The form a key is stored in. The service stamps the current contract."""
    return definition.model_copy(
        update={"contract": CURRENT_OUTCOME_CONTRACT}
    ).model_dump(by_alias=True, exclude_defaults=True)


def _same_meaning(a: OutcomeKeyDefinition, b: OutcomeKeyDefinition) -> bool:
    return a.model_copy(update={"contract": 0}) == b.model_copy(update={"contract": 0})


def _checked_outcome_key(key: str) -> str:
    try:
        return validate_outcome_key(key)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


def _key_conflict(key: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Outcome key {key!r} is already in use",
    )


async def authorize_factory_change(
    session: AsyncSession, user: AuthenticatedUser, factory_id: uuid.UUID | None
) -> None:
    """Check that ``user`` may put an automation in ``factory_id``, or take it
    out of its factory when ``factory_id`` is None.

    Membership is a factory-level act: features built on factories hand a
    factory's automations access to the factory's data. It needs
    ``manage_automations`` (403), even for the automation's creator, and the
    factory must belong to the caller's org (404). This takes no lock; call
    ``lock_factory_for_assignment`` right before the write.
    """
    if "manage_automations" not in user.permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins and owners can change an automation's factory",
        )
    if factory_id is not None:
        await get_org_factory(session, user.org_id, factory_id)


async def authorize_factory_for_create(
    session: AsyncSession, user: AuthenticatedUser, factory_id: uuid.UUID | None
) -> None:
    """``authorize_factory_change`` for a create request, where no factory
    asks for no check."""
    if factory_id is not None:
        await authorize_factory_change(session, user, factory_id)


def reject_factory_conflict(
    existing: Automation, requested_factory_id: uuid.UUID | None
) -> None:
    """Refuse a template re-enable that asks for a factory the existing
    automation is not in, rather than returning it as if the request applied.

    The re-enable stays a lookup with no write; ``PATCH`` moves the automation.
    """
    if requested_factory_id is None or existing.factory_id == requested_factory_id:
        return
    where = (
        f"in factory {existing.factory_id}"
        if existing.factory_id
        else "not in a factory"
    )
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"This template is already enabled as automation {existing.id}, which "
            f"is {where}; change its factory with PATCH /v1/{existing.id}"
        ),
    )


async def lock_factory_for_assignment(
    session: AsyncSession, org_id: uuid.UUID, factory_id: uuid.UUID | None
) -> None:
    """Keep the factory from being deleted until this transaction ends, or raise
    404 if it is already gone. Nothing to lock when ``factory_id`` is None.

    Call it right before the write, not before slow calls, so the lock is short.
    SQLite has no row locks, so a no-op write takes its single write lock
    instead: a delete then runs wholly before this (404 here) or wholly after the
    commit (409 for the new member).
    """
    if factory_id is None:
        return
    if using_sqlite():
        result = await session.execute(
            update(FactoryRow)
            .where(FactoryRow.org_id == org_id, FactoryRow.id == factory_id)
            .values(updated_at=FactoryRow.updated_at)
            .returning(FactoryRow.id)
            .execution_options(synchronize_session=False)
        )
        if result.first() is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Factory not found"
            )
    else:
        await get_org_factory(session, org_id, factory_id, lock="key_share")


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_factory(
    data: FactoryCreate,
    user: AuthenticatedUser = Depends(_require_manage_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> Factory:
    """Create a factory. A fresh install has none."""
    factory = FactoryRow(
        org_id=user.org_id,
        name=data.name,
        outcome_keys={
            key: _stored_definition(definition)
            for key, definition in data.outcome_keys.items()
        },
    )
    session.add(factory)
    await session.flush()
    await session.refresh(factory)
    return Factory.from_factory(factory, 0)


@router.get("")
async def list_factories(
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> FactoryListResponse:
    """List the org's factories with their live automation counts."""
    total = (
        await session.scalar(
            select(func.count(FactoryRow.id)).where(FactoryRow.org_id == user.org_id)
        )
        or 0
    )
    rows = await session.execute(
        select(FactoryRow, _live_automation_count())
        .where(FactoryRow.org_id == user.org_id)
        .order_by(FactoryRow.created_at.desc(), FactoryRow.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return FactoryListResponse(
        factories=[
            Factory.from_factory(factory, count) for factory, count in rows.all()
        ],
        total=total,
    )


@router.get("/{factory_id}")
async def get_factory(
    factory_id: uuid.UUID,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> Factory:
    """Get a factory."""
    factory = await get_org_factory(session, user.org_id, factory_id)
    count = await _count_live(session, factory.id)
    return Factory.from_factory(factory, count)


@router.patch("/{factory_id}")
async def rename_factory(
    factory_id: uuid.UUID,
    data: FactoryUpdate,
    user: AuthenticatedUser = Depends(_require_manage_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> Factory:
    """Rename a factory."""
    factory = await get_org_factory(session, user.org_id, factory_id)
    assert_direct_factory_edit_allowed(factory)
    factory.name = data.name
    await session.flush()
    await session.refresh(factory)
    count = await _count_live(session, factory.id)
    return Factory.from_factory(factory, count)


@router.get("/{factory_id}/outcome-keys")
async def get_factory_outcome_keys(
    factory_id: uuid.UUID,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> dict[str, OutcomeKeyDefinition]:
    factory = await get_org_factory(session, user.org_id, factory_id)
    return OutcomeKeys.read(factory.outcome_keys).supported


@router.put("/{factory_id}/outcome-keys/{key}")
async def put_factory_outcome_key(
    factory_id: uuid.UUID,
    key: str,
    data: OutcomeKeyDefinition,
    user: AuthenticatedUser = Depends(_require_manage_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> Factory:
    _checked_outcome_key(key)
    factory = await get_org_factory(session, user.org_id, factory_id, lock="update")
    assert_direct_factory_edit_allowed(factory)
    keys = _outcome_keys(factory)
    current = (
        OutcomeKeys.read({key: keys[key]}).supported.get(key) if key in keys else None
    )
    unreadable = key in keys and current is None
    changed = unreadable or (current is not None and not _same_meaning(current, data))
    if changed and await factory_outcome_key_in_use(session, factory.id, key):
        raise _key_conflict(key)
    if key not in keys and len(keys) >= MAX_OUTCOME_KEYS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "Too many outcome keys"
        )
    if changed or current is None:
        keys[key] = _stored_definition(data)
        factory.outcome_keys = keys
        await session.flush()
        await session.refresh(factory)
    count = await _count_live(session, factory.id)
    return Factory.from_factory(factory, count)


@router.delete(
    "/{factory_id}/outcome-keys/{key}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_factory_outcome_key(
    factory_id: uuid.UUID,
    key: str,
    user: AuthenticatedUser = Depends(_require_manage_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> None:
    _checked_outcome_key(key)
    factory = await get_org_factory(session, user.org_id, factory_id, lock="update")
    assert_direct_factory_edit_allowed(factory)
    keys = _outcome_keys(factory)
    if key not in keys:
        return
    if await factory_outcome_key_in_use(session, factory.id, key):
        raise _key_conflict(key)
    keys.pop(key)
    factory.outcome_keys = keys
    await session.flush()


# A factory has one page for now. A row is keyed by its page id, so more pages
# later need no migration.
_PAGE_ID = "default"


@router.get("/{factory_id}/pages/default")
async def get_factory_page(
    factory_id: uuid.UUID,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FactoryPage:
    """The page and its saved layout. Reading never creates the page.

    Each placement's saved options are merged into its ``view``, for clients
    that read them there (Canvas 1.58.0 and earlier).
    """
    factory = await get_org_factory(session, user.org_id, factory_id)
    row = await session.get(FactoryPageRow, (factory.id, _PAGE_ID))
    return await _page_with_options(session, factory, row)


async def _page_with_options(
    session: AsyncSession, factory: FactoryRow, row: FactoryPageRow | None
) -> FactoryPage:
    cards = None if row is None else row.cards
    options = await page_options(session, factory, cards)
    if cards is None and options:
        # The page shows the default layout, and some of its placements have
        # options. Older clients read options only from saved placements, so
        # the default layout is returned as placements (nothing is stored).
        cards = default_layout(factory, options)
    return FactoryPage(
        cards=with_options(cards, options), version=0 if row is None else row.version
    )


def _check_placement_views(factory: FactoryRow, data: FactoryPageUpdate) -> None:
    """422 for a placement view with a field its card's key cannot take."""
    errors = []
    for index, placement in enumerate(data.cards or []):
        view = MetricCardDefaultView.from_placement_view(
            placement.view.model_dump(exclude_none=True)
        )
        if message := saved_view_error(factory, placement.card_id, view):
            errors.append(
                {
                    "type": "view_not_supported",
                    "loc": ["body", "cards", index, "view"],
                    "msg": message,
                }
            )
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, errors)


@router.put("/{factory_id}/pages/default")
async def put_factory_page(
    factory_id: uuid.UUID,
    data: FactoryPageUpdate,
    user: AuthenticatedUser = Depends(_require_manage_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FactoryPage:
    """Replace the page's layout. 409 when someone else saved it in the meantime.

    Spec-managed factories are allowed: the layout is the users' part, and a spec
    update never writes it. A card id is not checked against the factory's
    declarations, so a page still saves after a spec update removed one of its
    cards. A declared card's view is checked against its key: a field the key
    cannot take is a 422, since the card's reads would leave it out.

    The layout stores only ``size`` in a placement's ``view``. The option fields
    (deprecated here) are saved as the placement's options in the same
    transaction: one sent with a value is set, one sent as ``null`` is cleared,
    and one left out keeps what is saved. ``cards: null`` keeps the options of
    the default layout's placements, which are card ids.
    """
    factory = await get_org_factory(session, user.org_id, factory_id)
    await lock_page_writes(session, factory.id)
    await session.refresh(factory)
    _check_placement_views(factory, data)
    sent = [card.model_dump(mode="json") for card in data.cards or []]
    cards = None if data.cards is None else [layout_placement(p) for p in sent]
    if data.version == 0:
        insert = sqlite_insert if using_sqlite() else pg_insert
        statement = (
            insert(FactoryPageRow)
            .values(factory_id=factory.id, page_id=_PAGE_ID, cards=cards, version=1)
            .on_conflict_do_nothing()
        )
    else:
        statement = (
            update(FactoryPageRow)
            .where(
                FactoryPageRow.factory_id == factory.id,
                FactoryPageRow.page_id == _PAGE_ID,
                FactoryPageRow.version == data.version,
            )
            .values(cards=cards, version=data.version + 1)
        )
    saved = await session.execute(statement.returning(FactoryPageRow))
    row = saved.scalars().first()
    if row is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Someone else changed this page. Load it again."
        )
    await sweep_page_options(session, factory, cards)
    await save_sent_options(
        session,
        factory,
        {
            card.key: (card.card_id, options)
            for card in data.cards or []
            if (options := sent_options(card.view))
        },
    )
    return await _page_with_options(session, factory, row)


@router.delete("/{factory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_factory(
    factory_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(_require_manage_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
    client: httpx.AsyncClient = Depends(get_http_client),
) -> None:
    """Delete a factory that no live automation belongs to.

    Soft-deleted automations that still reference it are detached in the same
    transaction. After it commits, the OpenHands server is told so it can remove
    what it keeps for the factory; that notification never blocks or undoes the
    delete.
    """
    factory = await get_org_factory(session, user.org_id, factory_id, lock="update")
    assert_direct_factory_edit_allowed(factory)

    # Loaded and set through the ORM, not left to the foreign key's SET NULL, so
    # each detach reaches the automation change audit.
    detached = await session.scalars(
        select(Automation).where(
            Automation.factory_id == factory.id, Automation.deleted_at.is_not(None)
        )
    )
    for automation in detached:
        assert_direct_automation_edit_allowed(automation)
        assert_direct_factory_edit_allowed(factory)
        automation.factory_id = None
    await session.flush()

    # One statement checks for live members and deletes, so on SQLite an
    # assignment cannot commit between the two. On PostgreSQL the row lock above
    # already holds assignments back, and this statement reads after it.
    deleted = await session.execute(
        delete(FactoryRow)
        .where(
            FactoryRow.id == factory.id,
            ~exists().where(
                Automation.factory_id == factory.id, Automation.deleted_at.is_(None)
            ),
        )
        .returning(FactoryRow.id)
        .execution_options(synchronize_session=False)
    )
    if deleted.first() is None:
        live = await _count_live(session, factory.id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Factory has {live} live automation{'s' if live != 1 else ''}; "
                "remove them from it first"
            ),
        )
    await session.commit()
    background_tasks.add_task(notify_factory_deleted, client, user.org_id, factory_id)
