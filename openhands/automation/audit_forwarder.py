"""Feeds the enterprise Audit Log from the automation change record.

Every change to an automation is one ``automation_change_events`` row, written
by the hook in ``utils/change_events.py``. A row stays ``audit_pending`` until
this loop has sent it to the OpenHands server
(``POST /api/service/audit-events``) with the row id as the event id. The
server ignores an id it already has, so a row is sent again until the server
answers 204: an event is not lost while the server is down or does not have
the route yet.

Field names only leave this service, as in the change record: never a value.

The loop does not run in local mode, which has no OpenHands server, or
without a service key.
"""

import asyncio
import logging
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.automation.config import ServiceSettings
from openhands.automation.db import using_sqlite
from openhands.automation.models import (
    Automation,
    AutomationChangeActorKind,
    AutomationChangeEvent,
)
from openhands.automation.utils.enterprise_client import (
    EnterpriseClientError,
    send_audit_event,
)
from openhands.automation.utils.time import ensure_utc


logger = logging.getLogger(__name__)

FORWARD_INTERVAL = 10.0
BATCH_SIZE = 100

_UPDATED = "automation.updated"
# Audit Log action per change-record action. A Git sync row has the same
# action behind a ``git_sync_`` prefix. Any other label is an edit.
_ACTIONS = {
    "create": "automation.created",
    "update": _UPDATED,
    "enable": "automation.enabled",
    "disable": "automation.disabled",
    "delete": "automation.deleted",
    "run_as_change": "automation.run_as_changed",
}


def _audit_event(change: AutomationChangeEvent, name: str | None) -> dict[str, Any]:
    """The body of ``POST /api/service/audit-events`` for one change row.

    ``name`` is the automation's name, or None when its row is gone.
    """
    action = _ACTIONS.get(change.action.removeprefix("git_sync_"), _UPDATED)
    event: dict[str, Any] = {
        "event_id": str(change.id),
        "occurred_at": ensure_utc(change.created_at).isoformat(),
        "org_id": str(change.org_id),
        "action": action,
        "category": "automation",
        "target_type": "automation",
        "target_id": str(change.automation_id),
        "target_name": name or str(change.automation_id),
        # An edit names what changed. Any other action says it all, and its
        # row lists only the columns that action always sets.
        "changes": [{"field": field} for field in change.changed_fields]
        if action == _UPDATED
        else [],
    }
    if change.actor_user_id is not None:
        event["actor_user_id"] = str(change.actor_user_id)
    elif change.actor_kind == AutomationChangeActorKind.GIT_SYNC:
        event["actor_type"] = "git_sync"
    else:
        event["actor_type"] = "system"
    return event


async def forward_pending_changes(
    session_factory: async_sessionmaker[AsyncSession], client: httpx.AsyncClient
) -> str | None:
    """Send the oldest pending changes to the Audit Log, one batch.

    Returns why the batch stopped early, or None when every row of it is done.
    A row is done when the server answers 204. It is also done when the server
    refuses it as invalid (422): sending it again cannot help, and it would
    hold up every later row.
    """
    query = (
        select(AutomationChangeEvent, Automation.name)
        .outerjoin(Automation, Automation.id == AutomationChangeEvent.automation_id)
        .where(AutomationChangeEvent.audit_pending)
        .order_by(AutomationChangeEvent.created_at, AutomationChangeEvent.id)
        .limit(BATCH_SIZE)
    )
    if not using_sqlite():
        # Another replica skips the rows this one is sending.
        query = query.with_for_update(skip_locked=True, of=AutomationChangeEvent)

    async with session_factory() as session:
        rows = (await session.execute(query)).all()
        try:
            for change, name in rows:
                try:
                    status = await send_audit_event(client, _audit_event(change, name))
                except EnterpriseClientError as exc:
                    return str(exc)
                if status == 422:
                    logger.error(
                        "The Audit Log refused automation change %s as invalid; "
                        "it is not sent again",
                        change.id,
                    )
                elif status != 204:
                    return f"HTTP {status}"
                change.audit_pending = False
        finally:
            # Keep what was sent, also when the batch stops early.
            await session.commit()
    return None


async def audit_forward_loop(
    session_factory: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    settings: ServiceSettings,
    shutdown_event: asyncio.Event,
) -> None:
    if settings.is_local_mode or not settings.service_key:
        return
    # Logged when it changes, not on every tick of an outage.
    last_problem: str | None = None
    while not shutdown_event.is_set():
        try:
            problem = await forward_pending_changes(session_factory, client)
        except Exception:
            logger.exception("Error sending automation changes to the Audit Log")
        else:
            if problem and problem != last_problem:
                logger.warning(
                    "Automation changes are not reaching the Audit Log (%s); "
                    "they stay pending and are sent again",
                    problem,
                )
            elif last_problem and not problem:
                logger.info("Automation changes are reaching the Audit Log again")
            last_problem = problem
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=FORWARD_INTERVAL)
        except TimeoutError:
            pass
