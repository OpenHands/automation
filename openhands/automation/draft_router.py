"""API routes for saved automation setup drafts.

Draft rows hold partial setup UI state. A draft is materialized into a disabled
Automation only when it validates and the user manually dispatches it for a test
run.
"""

import logging
import uuid
from datetime import datetime
from typing import Any, cast

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from pydantic import BaseModel, ValidationError
from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.auth import (
    AuthenticatedUser,
    get_http_client,
    require_permission,
)
from openhands.automation.capabilities_router import (
    _cron_errors,
    _event_type_errors,
    _schema_errors,
    concurrency_pool_id_errors,
    factory_id_errors,
)
from openhands.automation.concurrency import (
    lock_dispatch_admission,
    lock_pool_change,
    lock_pool_for_assignment,
)
from openhands.automation.db import get_session, rollback_tasks, using_sqlite
from openhands.automation.draft_schemas import (
    FINAL_DRAFT_MODELS,
    DraftModel,
    normalize_draft_body,
)
from openhands.automation.git_sync import mark_git_sync_dirty
from openhands.automation.models import (
    Automation,
    AutomationDraft,
    AutomationState,
    AutomationVisibility,
    TarballUpload,
    UploadStatus,
)
from openhands.automation.observability import (
    add_event,
    automation_attributes,
    current_span_context,
    span,
)
from openhands.automation.preset_router import (
    CreatePluginAutomationRequest,
    CreatePromptAutomationRequest,
    _bytes_to_async_iter,
    _delete_storage_object_best_effort,
    _generate_plugin_tarball,
    _generate_tarball,
    _get_preset_entrypoint,
    _resolve_experiment_variant_models,
    _safe_truncate,
)
from openhands.automation.schemas import (
    AutomationDraftListResponse,
    AutomationDraftResponse,
    AutomationRunResponse,
    CreateAutomationDraftRequest,
    CreateAutomationRequest,
    CronTrigger,
    DraftDispatchRequest,
    DraftEndpoint,
    DraftValidationError,
    EventTrigger,
    UpdateAutomationDraftRequest,
)
from openhands.automation.storage import FileStore, get_file_store
from openhands.automation.telemetry import (
    capture_automation_event,
    get_request_telemetry_context,
)
from openhands.automation.utils import utcnow
from openhands.automation.utils.event_sources import get_event_source_delivery
from openhands.automation.utils.model_profiles import (
    ensure_agent_profile_exists,
    resolve_model_profile_for_user,
    validate_agent_profile_combination,
    validate_model_profile_for_user,
)
from openhands.automation.utils.run import (
    create_pending_run,
    skip_pending_runs_for_disabled_automation,
)
from openhands.automation.utils.run_as import (
    ResolvedRunAs,
    assign_upload_to_run_as,
    require_automation_creator,
    resolve_run_as,
)
from openhands.automation.utils.tarball_validation import (
    build_internal_url,
    build_upload_storage_path,
    validate_tarball_path,
)
from openhands.automation.utils.timeout import default_automation_timeout
from openhands.automation.utils.visibility import visible_to
from openhands.automation.webhook_policy import trigger_webhook_validation_errors


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/drafts", tags=["Automation Drafts"])

# As with creating an automation, any org member may work with their own
# drafts: a draft belongs to whoever saved it, and every route reads only the
# caller's own drafts (``_draft_visible_to``).
_require_view_automations = require_permission("view_automations")


async def _assert_org_automation_exists(
    session: AsyncSession, automation_id: uuid.UUID, user: AuthenticatedUser
) -> None:
    result = await session.execute(
        select(Automation.id).where(
            Automation.id == automation_id,
            visible_to(user),
            Automation.deleted_at.is_(None),
        )
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Automation not found")


def _draft_visible_to(user: AuthenticatedUser) -> ColumnElement[bool]:
    """Filter for the drafts the user may see: the ones they saved.

    A draft is hidden from everyone else in the org, whatever its
    ``visibility`` and whatever the caller's permissions, so nobody is shown a
    draft they may not edit, dispatch or delete.
    """
    return and_(
        AutomationDraft.org_id == user.org_id,
        AutomationDraft.user_id == user.user_id,
    )


async def _get_org_draft(
    session: AsyncSession, draft_id: uuid.UUID, user: AuthenticatedUser
) -> AutomationDraft:
    result = await session.execute(
        select(AutomationDraft).where(
            AutomationDraft.id == draft_id,
            _draft_visible_to(user),
            AutomationDraft.deleted_at.is_(None),
        )
    )
    draft = result.scalars().first()
    if draft is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail="Automation draft not found"
        )
    return draft


async def _lock_draft_materialized_automation_id(
    session: AsyncSession, draft: AutomationDraft, user: AuthenticatedUser
) -> uuid.UUID | None:
    """Lock the live draft row and return its current materialization pointer.

    The caller holds the dispatch admission lock, so this read sees every
    committed materialization and serializes with a concurrent delete.
    """
    query = select(AutomationDraft.materialized_automation_id).where(
        AutomationDraft.id == draft.id,
        _draft_visible_to(user),
        AutomationDraft.deleted_at.is_(None),
    )
    if not using_sqlite():
        query = query.with_for_update()
    row = (await session.execute(query)).one_or_none()
    if row is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail="Automation draft not found"
        )
    return row.materialized_automation_id


def _draft_run_as_user_id(draft: AutomationDraft) -> uuid.UUID:
    """The user the draft's automation runs as: its service account, if any."""
    run_as = draft.draft_body.get("run_as_user_id")
    return uuid.UUID(run_as) if run_as else draft.user_id


def _draft_visibility(draft: AutomationDraft) -> AutomationVisibility:
    """The visibility the draft's automation is stored with: private only when
    the draft asks for it and runs as a person."""
    body = draft.draft_body
    if body.get("visibility") == AutomationVisibility.PRIVATE and not body.get(
        "run_as_user_id"
    ):
        return AutomationVisibility.PRIVATE
    return AutomationVisibility.ORGANIZATION


async def _get_live_materialized_draft_automation(
    session: AsyncSession, draft: AutomationDraft, run_as_user_id: uuid.UUID
) -> Automation | None:
    """The draft's materialized automation, if it is still the draft's own.

    ``run_as_user_id`` is the identity the automation is materialized under
    (the caller, or the draft's service account): an automation that runs as
    someone else is not reused.
    """
    if draft.materialized_automation_id is None:
        return None
    automation = await session.get(Automation, draft.materialized_automation_id)
    if (
        automation is None
        or automation.org_id != draft.org_id
        or automation.deleted_at is not None
        or automation.user_id != run_as_user_id
        or automation.state != AutomationState.DRAFT
    ):
        return None
    return automation


async def _delete_materialized_draft_automation(
    session: AsyncSession,
    draft: AutomationDraft,
    run_as_user_id: uuid.UUID,
    *,
    deleted_at: datetime,
    reason: str,
) -> None:
    """Soft-delete the draft's materialized automation and skip its runs.

    Used when the draft is deleted, or when its run-as identity changes.
    """
    automation = await _get_live_materialized_draft_automation(
        session, draft, run_as_user_id
    )
    if automation is None:
        return
    automation.enabled = False
    automation.deleted_at = deleted_at
    await skip_pending_runs_for_disabled_automation(
        session,
        automation.id,
        reason=reason,
        completed_at=deleted_at,
        include_manual=True,
    )
    await mark_git_sync_dirty(session, automation)


def _draft_name(name: str | None, draft_body: dict[str, Any]) -> str | None:
    if name:
        return name
    body_name = draft_body.get("name")
    return body_name if isinstance(body_name, str) and body_name.strip() else None


def _errors_to_json(errors: list[DraftValidationError]) -> list[dict[str, Any]]:
    return [error.model_dump() for error in errors]


def _normalize_draft_body_or_422(
    endpoint: DraftEndpoint, draft_body: dict[str, Any]
) -> dict[str, Any]:
    try:
        return normalize_draft_body(endpoint, draft_body)
    except ValidationError as e:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": "Draft body does not match endpoint schema",
                "errors": _errors_to_json(_schema_errors(e)),
            },
        ) from e


async def _validate_draft_body(
    endpoint: DraftEndpoint,
    draft_body: dict[str, Any],
    request: Request,
    user: AuthenticatedUser,
    session: AsyncSession,
) -> tuple[DraftModel | None, ResolvedRunAs | None, list[DraftValidationError]]:
    """Validate a draft body; returns the parsed body, its resolved run-as
    identity (None when it does not resolve) and the validation errors."""
    try:
        normalized_draft = normalize_draft_body(endpoint, draft_body)
        draft = FINAL_DRAFT_MODELS[endpoint].model_validate(normalized_draft)
    except ValidationError as e:
        return None, None, _schema_errors(e)

    errors: list[DraftValidationError] = []
    run_as: ResolvedRunAs | None = None
    try:
        run_as = await resolve_run_as(
            draft.run_as_user_id, user, get_http_client(request)
        )
    except HTTPException as e:
        errors.append(
            DraftValidationError(
                field="run_as_user_id",
                code=f"run_as_user_id_{e.status_code}",
                message=str(e.detail),
            )
        )

    try:
        validate_agent_profile_combination(draft.agent_profile_id, draft.model)
        await ensure_agent_profile_exists(
            draft.agent_profile_id,
            request,
            user,
            runs_as_user_id=draft.run_as_user_id,
        )
    except HTTPException as e:
        if e.status_code == 422:
            errors.append(
                DraftValidationError(
                    field="agent_profile_id",
                    code="invalid_agent_profile",
                    message=str(e.detail),
                )
            )
        else:
            logger.warning("Draft validation could not check the agent profile: %s", e)

    try:
        validate_model_profile_for_user(draft.model, user)
    except HTTPException as e:
        errors.append(
            DraftValidationError(
                field="model",
                code="model_profile_not_found",
                message=str(e.detail),
            )
        )

    errors.extend(await factory_id_errors(draft.factory_id, user, session))
    errors.extend(
        await concurrency_pool_id_errors(draft.concurrency_pool_id, user, session)
    )

    if isinstance(draft, CreatePluginAutomationRequest):
        try:
            default_model = resolve_model_profile_for_user(draft.model, user)
            _resolve_experiment_variant_models(
                draft.variants, user, default_model=default_model
            )
        except HTTPException as e:
            errors.append(
                DraftValidationError(
                    field="variants",
                    code="variant_model_profile_not_found",
                    message=str(e.detail),
                )
            )

    if isinstance(draft, CreateAutomationRequest):
        try:
            await validate_tarball_path(
                tarball_path=draft.tarball_path,
                user_id=user.user_id,
                org_id=user.org_id,
                session=session,
            )
        except HTTPException as e:
            errors.append(
                DraftValidationError(
                    field="tarball_path",
                    code=f"tarball_path_{e.status_code}",
                    message=str(e.detail),
                )
            )

    trigger = draft.trigger
    if isinstance(trigger, CronTrigger):
        errors.extend(_cron_errors(trigger))
    elif isinstance(trigger, EventTrigger):
        errors.extend(
            await trigger_webhook_validation_errors(
                user.org_id, trigger.model_dump(), session
            )
        )
        delivery = await get_event_source_delivery(trigger.source, user.org_id, session)
        if delivery is None:
            errors.append(
                DraftValidationError(
                    field="trigger.source",
                    code="event_source_not_configured",
                    message=(
                        f"No event delivery is configured for '{trigger.source}' "
                        "events in this deployment."
                    ),
                )
            )
        else:
            errors.extend(_event_type_errors(trigger))

    return draft, run_as, errors


async def _refresh_validation(
    draft: AutomationDraft,
    request: Request,
    user: AuthenticatedUser,
    session: AsyncSession,
) -> tuple[DraftModel, ResolvedRunAs] | None:
    """Store the draft's validation result; returns the parsed body and its
    run-as identity when the draft is dispatchable."""
    parsed, run_as, errors = await _validate_draft_body(
        cast(DraftEndpoint, draft.endpoint), draft.draft_body, request, user, session
    )
    draft.validation_errors = _errors_to_json(errors) if errors else None
    draft.dispatchable = not errors
    if errors or parsed is None or run_as is None:
        return None
    return parsed, run_as


async def _write_generated_tarball(
    *,
    session: AsyncSession,
    file_store: FileStore,
    user: AuthenticatedUser,
    run_as: ResolvedRunAs,
    name: str,
    prefix: str,
    description: str,
    tarball_content: bytes,
) -> str:
    upload_id = uuid.uuid4()
    storage_path = build_upload_storage_path(user.org_id, run_as.user_id, upload_id)
    upload = TarballUpload(
        id=upload_id,
        user_id=run_as.user_id,
        org_id=user.org_id,
        name=f"{prefix}-{_safe_truncate(name, 50)}",
        description=_safe_truncate(description, 200),
        status=UploadStatus.UPLOADING,
        storage_path=storage_path,
    )

    try:
        size_bytes = await file_store.write_stream(
            path=storage_path,
            stream=_bytes_to_async_iter(tarball_content),
            content_type="application/x-tar",
        )
        upload.status = UploadStatus.COMPLETED
        upload.size_bytes = size_bytes
    except Exception as e:
        logger.exception("Failed to upload generated draft tarball: %s", e)
        upload.status = UploadStatus.FAILED
        upload.error_message = f"Upload failed: {e!s}"
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to upload tarball: {e!s}",
        )

    session.add(upload)
    rollback_tasks(session).add_task(
        _delete_storage_object_best_effort, file_store, storage_path
    )
    return build_internal_url(upload_id)


def _profile_and_model(body: DraftModel, user: AuthenticatedUser) -> dict[str, Any]:
    if body.agent_profile_id:
        return {"agent_profile_id": body.agent_profile_id, "model": None}
    return {
        "agent_profile_id": None,
        "model": resolve_model_profile_for_user(body.model, user),
    }


async def _materialize_raw_draft(
    body: CreateAutomationRequest,
    user: AuthenticatedUser,
    run_as: ResolvedRunAs,
    session: AsyncSession,
) -> dict[str, Any]:
    # Validated against the caller; the upload then moves to the run-as identity.
    await validate_tarball_path(
        tarball_path=body.tarball_path,
        user_id=user.user_id,
        org_id=user.org_id,
        session=session,
    )
    await assign_upload_to_run_as(session, body.tarball_path, user.org_id, run_as)
    preset_metadata = None
    if body.template is not None:
        preset_metadata = {"template": body.template.model_dump(exclude_none=True)}
    return {
        "name": body.name,
        "tags": body.tags,
        "description": body.description,
        "prompt": None,
        "preset_metadata": preset_metadata,
        **_profile_and_model(body, user),
        "trigger": body.trigger.model_dump(),
        "observability_associations": body.observability_associations,
        "tarball_path": body.tarball_path,
        "setup_script_path": body.setup_script_path,
        "entrypoint": body.entrypoint,
        "timeout": default_automation_timeout(body.timeout),
        "keep_alive": body.keep_alive,
    }


async def _materialize_prompt_draft(
    body: CreatePromptAutomationRequest,
    user: AuthenticatedUser,
    run_as: ResolvedRunAs,
    session: AsyncSession,
    file_store: FileStore,
) -> dict[str, Any]:
    tarball_content = _generate_tarball(body.prompt, repos=body.repos)
    tarball_path = await _write_generated_tarball(
        session=session,
        file_store=file_store,
        user=user,
        run_as=run_as,
        name=body.name,
        prefix="draft-prompt-automation",
        description=(
            f"Draft test generated from prompt: {_safe_truncate(body.prompt, 100)}"
        ),
        tarball_content=tarball_content,
    )
    preset_metadata: dict[str, Any] = {"preset_type": "prompt", "prompt": body.prompt}
    if body.repos:
        preset_metadata["repos"] = [r.model_dump(exclude_none=True) for r in body.repos]
    if body.template is not None:
        preset_metadata["template"] = body.template.model_dump(exclude_none=True)
    return {
        "name": body.name,
        "description": body.description,
        "prompt": body.prompt,
        "preset_metadata": preset_metadata,
        **_profile_and_model(body, user),
        "trigger": body.trigger.model_dump(),
        "observability_associations": body.observability_associations,
        "tarball_path": tarball_path,
        "setup_script_path": "setup.sh",
        "entrypoint": _get_preset_entrypoint(),
        "timeout": default_automation_timeout(body.timeout),
        "keep_alive": body.keep_alive,
        # The draft's test run spends what the published automation would.
        "max_budget_per_run": body.max_budget_per_run,
    }


async def _materialize_plugin_draft(
    body: CreatePluginAutomationRequest,
    user: AuthenticatedUser,
    run_as: ResolvedRunAs,
    session: AsyncSession,
    file_store: FileStore,
) -> dict[str, Any]:
    profile_and_model = _profile_and_model(body, user)
    variants = _resolve_experiment_variant_models(
        body.variants, user, default_model=profile_and_model["model"]
    )
    tarball_content = _generate_plugin_tarball(
        body.plugins,
        body.prompt,
        repos=body.repos,
        experiment_id=body.experiment_id,
        variants=variants,
    )
    tarball_path = await _write_generated_tarball(
        session=session,
        file_store=file_store,
        user=user,
        run_as=run_as,
        name=body.name,
        prefix="draft-plugin-automation",
        description=f"Draft plugin automation test: {_safe_truncate(body.name, 100)}",
        tarball_content=tarball_content,
    )
    preset_metadata: dict[str, Any] = {"preset_type": "plugin", "prompt": body.prompt}
    if body.plugins:
        preset_metadata["plugins"] = [
            p.model_dump(exclude_none=True) for p in body.plugins
        ]
    if body.repos:
        preset_metadata["repos"] = [r.model_dump(exclude_none=True) for r in body.repos]
    if body.template is not None:
        preset_metadata["template"] = body.template.model_dump(exclude_none=True)
    return {
        "name": body.name,
        "description": body.description,
        "prompt": body.prompt,
        "preset_metadata": preset_metadata,
        **profile_and_model,
        "trigger": body.trigger.model_dump(),
        "observability_associations": body.observability_associations,
        "tarball_path": tarball_path,
        "setup_script_path": "setup.sh",
        "entrypoint": _get_preset_entrypoint(),
        "timeout": default_automation_timeout(body.timeout),
        "keep_alive": body.keep_alive,
    }


async def _materialize_draft(
    draft: AutomationDraft,
    parsed: BaseModel,
    run_as: ResolvedRunAs,
    user: AuthenticatedUser,
    request: Request,
    session: AsyncSession,
    file_store: FileStore,
) -> Automation:
    """Create or overwrite the draft's DRAFT-state automation.

    ``run_as`` is the identity ``_refresh_validation`` resolved for ``parsed``.
    """
    if isinstance(parsed, CreateAutomationRequest):
        values = await _materialize_raw_draft(parsed, user, run_as, session)
    elif isinstance(parsed, CreatePromptAutomationRequest):
        values = await _materialize_prompt_draft(
            parsed, user, run_as, session, file_store
        )
    elif isinstance(parsed, CreatePluginAutomationRequest):
        values = await _materialize_plugin_draft(
            parsed, user, run_as, session, file_store
        )
    else:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Unsupported draft endpoint",
        )

    # Staging above may involve remote artifact work. Only now take the
    # admission lock, then refresh the draft pointer before choosing whether to
    # reuse or create the materialized automation. Without this, two first
    # test dispatches can both create an automation and one pointer wins,
    # orphaning the other live automation (and its pool membership).
    with session.no_autoflush:
        await lock_dispatch_admission(session)
        draft.materialized_automation_id = await _lock_draft_materialized_automation_id(
            session, draft, user
        )
    automation = await _get_live_materialized_draft_automation(
        session, draft, run_as.user_id
    )

    values.update(
        {
            "enabled": False,
            "state": AutomationState.DRAFT,
            "disabled_reason": None,
            "disabled_detail": None,
            "disabled_at": None,
            # A private automation's test run is as hidden as the automation.
            "visibility": parsed.visibility,
            "concurrency_pool_id": parsed.concurrency_pool_id,
        }
    )
    if automation is None:
        await lock_pool_for_assignment(session, user.org_id, parsed.concurrency_pool_id)
        automation = Automation(
            id=uuid.uuid4(),
            user_id=run_as.user_id,
            run_as_kind=run_as.kind,
            created_by_user_id=user.user_id,
            org_id=user.org_id,
            telemetry_distinct_id=get_request_telemetry_context(
                request
            ).frontend_distinct_id,
            **values,
        )
        session.add(automation)
        draft.materialized_automation_id = automation.id
    else:
        await lock_pool_change(session, user, automation, parsed.concurrency_pool_id)
        for field, value in values.items():
            setattr(automation, field, value)
    await session.flush()
    await mark_git_sync_dirty(session, automation)
    return automation


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_draft(
    body: CreateAutomationDraftRequest,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationDraftResponse:
    if body.source_automation_id is not None:
        await _assert_org_automation_exists(session, body.source_automation_id, user)
    draft_body = _normalize_draft_body_or_422(body.endpoint, body.draft)
    draft = AutomationDraft(
        user_id=user.user_id,
        org_id=user.org_id,
        endpoint=body.endpoint,
        name=_draft_name(body.name, draft_body),
        draft_body=draft_body,
        source_automation_id=body.source_automation_id,
    )
    session.add(draft)
    await session.flush()
    await _refresh_validation(draft, request, user, session)
    await session.flush()
    await session.refresh(draft)
    return AutomationDraftResponse.model_validate(draft)


@router.get("")
async def list_drafts(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationDraftListResponse:
    base_query = select(AutomationDraft).where(
        _draft_visible_to(user),
        AutomationDraft.deleted_at.is_(None),
    )
    total = (
        await session.execute(select(func.count()).select_from(base_query.subquery()))
    ).scalar() or 0
    result = await session.execute(
        base_query.order_by(AutomationDraft.updated_at.desc())
        .offset(offset)
        .limit(limit)
    )
    return AutomationDraftListResponse(
        drafts=[
            AutomationDraftResponse.model_validate(draft) for draft in result.scalars()
        ],
        total=total,
    )


@router.get("/{draft_id}")
async def get_draft(
    draft_id: uuid.UUID,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationDraftResponse:
    draft = await _get_org_draft(session, draft_id, user)
    return AutomationDraftResponse.model_validate(draft)


@router.patch("/{draft_id}")
async def update_draft(
    draft_id: uuid.UUID,
    body: UpdateAutomationDraftRequest,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationDraftResponse:
    draft = await _get_org_draft(session, draft_id, user)
    endpoint = cast(DraftEndpoint, body.endpoint or draft.endpoint)
    draft_body = body.draft if body.draft is not None else draft.draft_body
    draft_body = _normalize_draft_body_or_422(endpoint, draft_body)
    old_run_as_user_id = _draft_run_as_user_id(draft)
    if body.endpoint is not None:
        draft.endpoint = body.endpoint
    if body.draft is not None or body.endpoint is not None:
        draft.draft_body = draft_body
    if _draft_run_as_user_id(draft) != old_run_as_user_id:
        # The materialized automation runs as the old identity, so the next
        # dispatch would not reuse it (``_get_live_materialized_draft_automation``).
        await _delete_materialized_draft_automation(
            session,
            draft,
            old_run_as_user_id,
            deleted_at=utcnow(),
            reason="Automation draft run-as identity changed",
        )
        draft.materialized_automation_id = None
    if body.draft is not None:
        # The next test run copies the whole draft; until then, keep its last
        # test run's automation as hidden as the draft now says.
        materialized = await _get_live_materialized_draft_automation(
            session, draft, _draft_run_as_user_id(draft)
        )
        if materialized is not None:
            materialized.visibility = _draft_visibility(draft)
    if body.name is not None or body.draft is not None:
        draft.name = _draft_name(body.name, draft_body)
    await _refresh_validation(draft, request, user, session)
    await session.flush()
    await session.refresh(draft)
    return AutomationDraftResponse.model_validate(draft)


@router.delete("/{draft_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_draft(
    draft_id: uuid.UUID,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> None:
    draft = await _get_org_draft(session, draft_id, user)
    deleted_at = utcnow()
    with session.no_autoflush:
        await lock_dispatch_admission(session)
        draft.materialized_automation_id = await _lock_draft_materialized_automation_id(
            session, draft, user
        )
        draft.deleted_at = deleted_at
    await _delete_materialized_draft_automation(
        session,
        draft,
        _draft_run_as_user_id(draft),
        deleted_at=deleted_at,
        reason="Automation draft deleted by user",
    )
    await session.flush()


@router.post("/{draft_id}/dispatch", status_code=status.HTTP_201_CREATED)
async def dispatch_draft(
    draft_id: uuid.UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    body: DraftDispatchRequest | None = None,
    user: AuthenticatedUser = Depends(require_automation_creator),
    session: AsyncSession = Depends(get_session, scope="function"),
    file_store: FileStore = Depends(get_file_store),
) -> AutomationRunResponse:
    draft = await _get_org_draft(session, draft_id, user)
    validated = await _refresh_validation(draft, request, user, session)
    if validated is None:
        await session.flush()
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "Draft is not dispatchable",
                "errors": draft.validation_errors or [],
            },
        )

    parsed, run_as = validated
    event_payload = body.event_payload if body is not None else None
    if event_payload is not None and not isinstance(parsed.trigger, EventTrigger):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="event_payload can only be used with event-triggered drafts",
        )

    automation = await _materialize_draft(
        draft, parsed, run_as, user, request, session, file_store
    )
    telemetry_context = get_request_telemetry_context(request)
    with span(
        "automation.manual_dispatch.receive",
        automation_attributes(
            automation,
            None,
            **{
                "automation.run.trigger_source": "manual",
                "automation.draft_id": str(draft.id),
            },
        ),
    ):
        run = await create_pending_run(
            session,
            automation,
            telemetry_distinct_id=telemetry_context.frontend_distinct_id,
            trigger_source="manual",
            triggered_by_user_id=user.user_id,
            event_payload=event_payload,
            observability_parent_span_context=current_span_context(),
        )
        run_created_attributes = automation_attributes(
            automation,
            run,
            **{"automation.draft_id": str(draft.id)},
        )
        with span("automation.route.run_created", run_created_attributes):
            add_event("automation.route.run_created", run_created_attributes)
    draft.last_test_run_id = run.id
    await session.flush()
    await session.refresh(run)
    background_tasks.add_task(
        capture_automation_event,
        "automation_run_created",
        request=request,
        user=user,
        automation=automation,
        run=run,
        properties={"trigger_source": "manual", "draft_id": str(draft.id)},
    )
    return AutomationRunResponse.model_validate(run)
