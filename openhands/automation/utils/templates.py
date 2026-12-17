"""Lookup for automations created from an extension catalog template.

Every creation path stores provenance under ``preset_metadata["template"]``, so
the lookup that makes creation idempotent belongs to none of them in particular.
"""

import uuid
from typing import Any, Protocol

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.auth import AuthenticatedUser
from openhands.automation.db import using_sqlite
from openhands.automation.models import (
    Automation,
    AutomationRunAsKind,
    AutomationState,
    AutomationVisibility,
)
from openhands.automation.schemas import AutomationResponse
from openhands.automation.utils.visibility import visible_to


# Documents the 200 a creation path returns when the template is already
# enabled, alongside its 201, in the OpenAPI schema.
TEMPLATE_EXISTS_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "model": AutomationResponse,
        "description": (
            "The caller already enabled this template; their existing "
            "automation is returned unchanged. Other members of the "
            "organization each get their own automation from it."
        ),
    },
}


def _runs_for(user: AuthenticatedUser) -> ColumnElement[bool]:
    """Filter for automations that still run on the caller's behalf: as the
    caller, or, for a caller who may manage service accounts' automations, as
    a service account. One a manager moved to run as themselves (``POST
    /v1/{id}/run-as``) is no longer the caller's install."""
    runs_as_caller = Automation.user_id == user.user_id
    if "manage_automations" not in user.permissions:
        return runs_as_caller
    return or_(runs_as_caller, Automation.run_as_kind == AutomationRunAsKind.SERVICE)


async def find_existing_template_automation(
    session: AsyncSession,
    user: AuthenticatedUser,
    template_id: str,
) -> Automation | None:
    """Find the caller's live automation created from the given template.

    Scoped to the member who enabled it (``created_by_user_id``), not the org:
    an automation runs as its owner, so handing another member's install back
    would drop the caller's trigger and config and send its runs' output to
    someone else's account.

    For the same reason the install must still be one the caller can see
    (``visible_to``) and that still runs for them (``_runs_for``): after a
    manager takes it over, the caller gets a new install rather than a row they
    can neither read nor manage.

    DRAFT rows are hidden artifacts materialized by a draft test dispatch, not
    installs of the template, so they are skipped; an INACTIVE install still
    counts and is returned.

    JSON extraction mirrors ``get_event_automations``: ``json_extract`` on
    SQLite, ``->``/``->>`` on PostgreSQL. Rows without provenance yield NULL and
    are excluded on both.

    Two concurrent creates can both miss the existing row, since no
    cross-database unique index on a JSON path is available; the earliest-created
    row wins subsequent lookups.
    """
    if using_sqlite():
        template_filter = func.json_extract(
            Automation.preset_metadata, "$.template.id"
        ) == literal(template_id)
    else:
        template_filter = Automation.preset_metadata.op("->")("template").op("->>")(
            "id"
        ) == literal(template_id)

    result = await session.execute(
        select(Automation)
        .where(
            visible_to(user),
            Automation.created_by_user_id == user.user_id,
            _runs_for(user),
            Automation.deleted_at.is_(None),
            Automation.state != AutomationState.DRAFT,
            template_filter,
        )
        .order_by(Automation.created_at.asc())
        .limit(1)
    )
    return result.scalars().first()


class _InstallRequest(Protocol):
    """The fields every template-carrying create request shares."""

    run_as_user_id: uuid.UUID | None
    visibility: AutomationVisibility

    @property
    def model_fields_set(self) -> set[str]: ...


def reject_template_install_conflict(
    existing: Automation, user: AuthenticatedUser, body: _InstallRequest
) -> None:
    """Refuse a template re-enable that explicitly asks for a ``visibility`` or
    ``run_as_user_id`` the existing automation does not have, as
    ``reject_factory_conflict`` does for a factory.

    Only fields the request names are compared, so a client that omits them
    still gets its install back. An explicit ``run_as_user_id: null`` asks for
    the caller. The re-enable stays a lookup with no write; ``PATCH`` changes
    visibility and ``POST /v1/{id}/run-as`` who it runs as.
    """
    requested = body.model_fields_set
    if "visibility" in requested:
        if existing.visibility != body.visibility:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"This template is already enabled as automation "
                    f"{existing.id}, whose visibility is "
                    f"{existing.visibility.value}; change it with PATCH "
                    f"/v1/{existing.id}"
                ),
            )
    if "run_as_user_id" in requested:
        run_as_user_id = body.run_as_user_id or user.user_id
        if existing.user_id != run_as_user_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"This template is already enabled as automation "
                    f"{existing.id}, which runs as {existing.user_id}; change "
                    f"who it runs as with POST /v1/{existing.id}/run-as"
                ),
            )
