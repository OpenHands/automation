"""FastAPI router for the automations CRUD API."""

import asyncio
import hashlib
import json
import logging
import re
import unicodedata
import uuid
from collections import Counter
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import RedirectResponse
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from openhands.automation.auth import (
    AuthenticatedUser,
    get_http_client,
    require_permission,
)
from openhands.automation.backends import get_backend
from openhands.automation.concurrency import (
    authorize_pool_change,
    lock_pool_change,
    lock_pool_for_assignment,
    reject_pool_conflict,
)
from openhands.automation.concurrency_router import run_responses
from openhands.automation.config import get_config
from openhands.automation.db import get_session, using_sqlite
from openhands.automation.factory.card_options import sweep_removed_cards
from openhands.automation.factory.metrics import collect_factory_outcome_keys
from openhands.automation.factory.router import (
    authorize_factory_change,
    authorize_factory_for_create,
    factory_outcome_key_in_use,
    get_org_factory,
    lock_factory_for_assignment,
    reject_factory_conflict,
)
from openhands.automation.factory.spec_protection import (
    assert_direct_automation_edit_allowed,
    is_factory_spec_managed_automation,
)
from openhands.automation.factory.specs import (
    FactoryAutomationPreview,
    FactoryPluginPreview,
    FactoryPluginSource,
    FactorySpecChangeEntry,
    FactorySpecChangeSource,
    FactorySpecChangeSummary,
    FactorySpecChangeType,
    FactorySpecDeleteResponse,
    FactorySpecInstallRequest,
    FactorySpecInstallResponse,
    FactorySpecPreflightRequest,
    FactorySpecPreflightResponse,
    FactorySpecUpdatePreviewResponse,
    FactorySpecUpdateRequest,
    preflight_factory_spec,
)
from openhands.automation.git_sync import mark_git_sync_dirty
from openhands.automation.models import (
    Automation,
    AutomationChangeEvent,
    AutomationDisableEvent,
    AutomationDraft,
    AutomationRun,
    AutomationRunAsKind,
    AutomationRunStatus,
    AutomationState as ModelAutomationState,
    AutomationVisibility,
    Factory as FactoryRow,
)
from openhands.automation.observability import (
    add_event,
    automation_attributes,
    current_span_context,
    span,
)
from openhands.automation.outcome_parser_registry import validate_parser_registry
from openhands.automation.plugin_secrets import preflight_secret_lookup
from openhands.automation.plugin_specs import (
    AutomationPluginManifest,
    AutomationPluginSource,
    CreatePluginSpecAutomationRequest,
    PluginSecretLookup,
    PluginSpecError,
    PluginSpecPreflightResponse,
    entrypoint_for_manifest,
    no_plugin_secrets,
    pin_plugin_refs,
    plugin_secret_names,
    preflight_manifest,
    resolve_suggested_trigger,
    setup_script_for_manifest,
    validate_plugin_config,
    validate_required_plugins,
)
from openhands.automation.preset_router import (
    dump_repos,
    regenerate_preset_tarball,
    repos_config_json,
)
from openhands.automation.schemas import (
    ALL_HANDS_NEEDS_SERVICE_ACCOUNT_ERROR,
    PRIVATE_SERVICE_ACCOUNT_ERROR,
    AutomationChangeListResponse,
    AutomationChangeResponse,
    AutomationListResponse,
    AutomationResponse,
    AutomationRunListResponse,
    AutomationRunResponse,
    AutomationTagCount,
    AutomationTagsResponse,
    ChangeRunAsRequest,
    CreateAutomationRequest,
    EventTrigger,
    Factory,
    FactoryMetrics,
    FactorySpecAutomationMetadata,
    FactorySpecAutomationPluginMetadata,
    FactorySpecMetadata,
    FactorySpecPluginMetadata,
    RunCompleteRequest,
    RunPhaseRequest,
    UpdateAutomationRequest,
    all_hands_keep_alive,
    continue_conversation_keep_alive,
)
from openhands.automation.storage import FileStore, get_file_store
from openhands.automation.tags import normalize_tag
from openhands.automation.telemetry import (
    automation_created_event,
    automation_created_properties,
    capture_automation_event,
    get_request_telemetry_context,
)
from openhands.automation.utils import utcnow
from openhands.automation.utils.api_key import (
    APIKeyError,
    get_api_key_for_automation_run,
)
from openhands.automation.utils.callback_error import format_callback_error
from openhands.automation.utils.change_events import AuditActor, set_audit_actor
from openhands.automation.utils.conversation_budget import (
    max_budget_per_run_conflict,
)
from openhands.automation.utils.conversation_outcome import (
    fetch_latest_finish_tool_response_for_run,
)
from openhands.automation.utils.enterprise_client import notify_factory_deleted
from openhands.automation.utils.event_sources import is_event_source_configured
from openhands.automation.utils.model_profiles import (
    ensure_agent_profile_exists,
    resolve_model_profile_for_user,
    validate_agent_profile_allowlists,
    validate_agent_profile_combination,
)
from openhands.automation.utils.run import (
    create_pending_run,
    record_first_run_outcome,
    skip_pending_runs_for_disabled_automation,
)
from openhands.automation.utils.run_as import (
    ResolvedRunAs,
    assign_upload_to_run_as,
    refuse_service_account,
    require_automation_creator,
    require_run_as_permission,
    resolve_run_as,
    verify_service_account,
)
from openhands.automation.utils.run_status_detail import (
    run_status_detail_from_callback_error,
)
from openhands.automation.utils.sandbox import cleanup_sandbox, pause_sandbox
from openhands.automation.utils.state import (
    automation_state_enabled,
    model_automation_state,
)
from openhands.automation.utils.tags import count_org_tags, has_tag
from openhands.automation.utils.tarball_validation import (
    get_org_upload,
    is_http_url,
    parse_internal_upload_id,
    validate_tarball_path,
)
from openhands.automation.utils.templates import (
    TEMPLATE_EXISTS_RESPONSE,
    find_existing_template_automation,
    reject_template_install_conflict,
)
from openhands.automation.utils.timeout import default_automation_timeout
from openhands.automation.utils.unhealthy import maybe_disable_unhealthy_automation
from openhands.automation.utils.visibility import visible_to
from openhands.automation.utils.webhook import is_builtin_source
from openhands.automation.webhook_policy import require_compatible_trigger


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Automations"])


_require_view_automations = require_permission("view_automations")


async def _assert_can_manage(automation: Automation, user: AuthenticatedUser) -> None:
    """Authorize a write operation on a specific automation.

    Admins and owners carry ``manage_automations`` and may edit, turn on or
    off, dispatch, cancel and delete any automation in their org, whoever
    created it. A member (view-only) may do so only for an automation they
    created — the "creator escape hatch." ``require_permission`` can't express
    this because it has no access to the automation row, so the check lives
    here in the handler path instead of in the dependency.

    An automation that runs as a service account has no creator escape: only
    holders of ``manage_automations`` pass, so the service account's own run
    key cannot edit, delete, dispatch or cancel the automation it runs.

    Callers must have already passed a ``view_automations`` dependency so
    the user is at least a member of the org.
    """
    if "manage_automations" in user.permissions:
        return
    if (
        automation.run_as_kind != AutomationRunAsKind.SERVICE
        and automation.user_id == user.user_id
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only admins, owners, or the automation creator can modify it",
    )


async def _get_draft_for_materialized_automation(
    session: AsyncSession, automation: Automation
) -> AutomationDraft | None:
    result = await session.execute(
        select(AutomationDraft).where(
            AutomationDraft.materialized_automation_id == automation.id,
            AutomationDraft.org_id == automation.org_id,
            AutomationDraft.deleted_at.is_(None),
        )
    )
    return result.scalars().first()


def _draft_not_dispatchable_error(draft: AutomationDraft) -> HTTPException:
    return HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={
            "message": "Draft is not dispatchable",
            "errors": draft.validation_errors or [],
        },
    )


async def _assert_normal_api_can_use_draft_artifact(
    session: AsyncSession, automation: Automation
) -> None:
    draft = await _get_draft_for_materialized_automation(session, automation)
    if automation.state != ModelAutomationState.DRAFT and draft is None:
        return

    if draft is not None and not draft.dispatchable:
        raise _draft_not_dispatchable_error(draft)

    raise HTTPException(
        status.HTTP_409_CONFLICT,
        detail=(
            "Draft automation artifacts must be dispatched or activated through "
            "the draft API so the current draft is validated and materialized"
        ),
    )


# --- CRUD ---


@router.post(
    "", status_code=status.HTTP_201_CREATED, responses=TEMPLATE_EXISTS_RESPONSE
)
async def create_automation(
    body: CreateAutomationRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(require_automation_creator),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationResponse:
    """Create a new automation.

    The tarball_path can be either:
    - Internal upload: oh-internal://uploads/{uuid} (from /v1/uploads)
    - External public URL: https://, s3://, or gs:// URLs

    An entry shipping its own tarball creates here rather than through a
    preset, so it may carry the same ``template`` provenance those accept.

    ``run_as_user_id`` creates it as a service account of the org (managers only).
    """
    validate_agent_profile_combination(body.agent_profile_id, body.model)
    await authorize_factory_for_create(session, user, body.factory_id)
    if body.concurrency_pool_id is not None:
        await authorize_pool_change(session, user, body.concurrency_pool_id)
    await validate_parser_registry(
        session, user.org_id, body.factory_id, body.outcome_parsers
    )

    # Enabling the same template twice returns the existing automation rather
    # than a duplicate. Before tarball validation, so a repeat enable costs one
    # query and leaves the new upload unreferenced rather than adopting it.
    if body.template is not None:
        existing = await find_existing_template_automation(
            session, user, body.template.id
        )
        if existing is not None:
            reject_factory_conflict(existing, body.factory_id)
            reject_pool_conflict(existing, body.concurrency_pool_id)
            reject_template_install_conflict(existing, user, body)
            response.status_code = status.HTTP_200_OK
            return AutomationResponse.model_validate(existing)

    # After the template lookup, so a repeat enable stays one query and does
    # not depend on the OpenHands API, and before the rest of the transaction.
    await ensure_agent_profile_exists(
        body.agent_profile_id, request, user, runs_as_user_id=body.run_as_user_id
    )

    run_as = await resolve_run_as(body.run_as_user_id, user, get_http_client(request))

    # Validate tarball_path (checks ownership for internal uploads). Always
    # against the caller: a service account owns an upload only after creation.
    await validate_tarball_path(
        tarball_path=body.tarball_path,
        user_id=user.user_id,
        org_id=user.org_id,
        session=session,
    )
    model = (
        None
        if body.agent_profile_id
        else resolve_model_profile_for_user(body.model, user)
    )

    preset_metadata: dict[str, Any] | None = None
    if body.template is not None:
        preset_metadata = {"template": body.template.model_dump(exclude_none=True)}

    state = model_automation_state(body.state, body.enabled)

    await require_compatible_trigger(user.org_id, body.trigger.model_dump(), session)

    auto = Automation(
        user_id=run_as.user_id,
        run_as_kind=run_as.kind,
        created_by_user_id=user.user_id,
        visibility=body.visibility,
        all_hands_mode=body.all_hands_mode,
        org_id=user.org_id,
        name=body.name,
        description=body.description,
        model=model,
        agent_profile_id=body.agent_profile_id,
        max_budget_per_run=body.max_budget_per_run,
        preset_metadata=preset_metadata,
        trigger=body.trigger.model_dump(),
        observability_associations=body.observability_associations,
        outcome_parsers=[parser.model_dump() for parser in body.outcome_parsers]
        if body.outcome_parsers is not None
        else None,
        tags=body.tags,
        factory_id=body.factory_id,
        concurrency_pool_id=body.concurrency_pool_id,
        tarball_path=body.tarball_path,
        setup_script_path=body.setup_script_path,
        entrypoint=body.entrypoint,
        timeout=default_automation_timeout(body.timeout),
        keep_alive=body.keep_alive,
        enabled=automation_state_enabled(state),
        state=state,
        telemetry_distinct_id=get_request_telemetry_context(
            request
        ).frontend_distinct_id,
    )
    # Before ``add``: the new row must not count as another user of the upload.
    await assign_upload_to_run_as(session, body.tarball_path, user.org_id, run_as)
    await lock_pool_for_assignment(session, user.org_id, body.concurrency_pool_id)
    await lock_factory_for_assignment(session, user.org_id, body.factory_id)
    session.add(auto)
    await session.flush()
    await session.refresh(auto)
    await mark_git_sync_dirty(session, auto)
    creation_properties: dict[str, Any] = {"creation_path": "raw"}
    if body.template is not None:
        creation_properties["template_id"] = body.template.id
        creation_properties["template_version"] = body.template.version
    creation_properties.update(await automation_created_properties(session, auto))
    background_tasks.add_task(
        capture_automation_event,
        automation_created_event(),
        request=request,
        user=user,
        automation=auto,
        properties=creation_properties,
    )
    return AutomationResponse.model_validate(auto)


@router.post(
    "/plugin-spec",
    status_code=status.HTTP_201_CREATED,
    responses=TEMPLATE_EXISTS_RESPONSE,
)
async def create_automation_from_plugin_spec(
    body: CreatePluginSpecAutomationRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(require_automation_creator),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationResponse:
    """Create an automation from an executable plugin specification."""
    await authorize_factory_for_create(session, user, body.factory_id)
    if body.concurrency_pool_id is not None:
        await authorize_pool_change(session, user, body.concurrency_pool_id)
    if body.template is not None:
        existing = await find_existing_template_automation(
            session, user, body.template.id
        )
        if existing is not None:
            reject_factory_conflict(existing, body.factory_id)
            reject_pool_conflict(existing, body.concurrency_pool_id)
            reject_template_install_conflict(existing, user, body)
            response.status_code = status.HTTP_200_OK
            return AutomationResponse.model_validate(existing)

    run_as = await resolve_run_as(body.run_as_user_id, user, get_http_client(request))

    runtime_fields = await _resolve_plugin_spec_runtime_fields(
        plugin=body.plugin,
        plugin_config=body.config,
        request=request,
        user=user,
        run_as_user_id=run_as.user_id,
        pin_ref=run_as.kind == AutomationRunAsKind.SERVICE,
        agent_profile_id=body.agent_profile_id,
    )
    trigger, keep_alive = await _plugin_spec_trigger_and_keep_alive(
        body.trigger, body.keep_alive, runtime_fields, user, session
    )
    try:
        keep_alive = all_hands_keep_alive(body.all_hands_mode, keep_alive)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if budget_conflict := max_budget_per_run_conflict(
        body.max_budget_per_run, trigger=trigger
    ):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, budget_conflict)

    state = model_automation_state(body.state, body.enabled)
    preset_metadata: dict[str, Any] = {"preset_type": "plugin_spec"}
    if body.template is not None:
        preset_metadata["template"] = body.template.model_dump(exclude_none=True)

    automation = _plugin_spec_automation(
        request,
        user,
        runtime_fields,
        trigger,
        state=state,
        user_id=run_as.user_id,
        run_as_kind=run_as.kind,
        visibility=body.visibility,
        all_hands_mode=body.all_hands_mode,
        name=body.name,
        preset_metadata=preset_metadata,
        factory_id=body.factory_id,
        concurrency_pool_id=body.concurrency_pool_id,
        max_budget_per_run=body.max_budget_per_run,
        observability_associations=body.observability_associations,
        timeout=default_automation_timeout(body.timeout),
        keep_alive=keep_alive,
    )
    await lock_pool_for_assignment(session, user.org_id, body.concurrency_pool_id)
    await lock_factory_for_assignment(session, user.org_id, body.factory_id)
    session.add(automation)
    await session.flush()
    await session.refresh(automation)
    await mark_git_sync_dirty(session, automation)
    background_tasks.add_task(
        capture_automation_event,
        automation_created_event(),
        request=request,
        user=user,
        automation=automation,
        properties={
            "creation_path": "plugin_spec",
            **await automation_created_properties(session, automation),
        },
    )
    return AutomationResponse.model_validate(automation)


@router.get(
    "/plugin-spec/preflight",
    response_model=PluginSpecPreflightResponse,
)
async def preflight_plugin_spec(
    source: str,
    ref: str | None = None,
    repo_path: str | None = None,
    user: AuthenticatedUser = Depends(_require_view_automations),  # noqa: ARG001
) -> PluginSpecPreflightResponse:
    """Read-only preflight of a plugin spec.

    Resolves and parses the plugin manifest (config schema, runtime profile
    requirements, suggested trigger) with no side effects. Used by launch
    flows to render typed config inputs and a default trigger before the user
    commits to creating an automation.
    """
    plugin = AutomationPluginSource(source=source, ref=ref, repo_path=repo_path)
    allow_local_sources = _allow_local_plugin_sources()
    try:
        resolved_ref, manifest = preflight_manifest(
            plugin, allow_local_sources=allow_local_sources
        )
        validate_required_plugins(
            manifest.runtime.plugins,
            allow_local_sources=allow_local_sources,
        )
        # Static suggested_trigger can be returned directly. Templated triggers
        # need config the preflight doesn't have, so return null and let the
        # frontend render the trigger once config is collected at install time.
        if manifest.suggested_trigger_template is None:
            suggested_trigger = resolve_suggested_trigger(manifest, {})
        else:
            suggested_trigger = None
    except PluginSpecError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    return PluginSpecPreflightResponse(
        manifest=manifest,
        resolved_ref=resolved_ref,
        suggested_trigger=suggested_trigger,
    )


@router.post(
    "/factory-spec/preflight",
    response_model=FactorySpecPreflightResponse,
)
async def preflight_factory_spec_endpoint(
    body: FactorySpecPreflightRequest,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
) -> FactorySpecPreflightResponse:
    """Read-only preflight of a factory plugin spec."""
    return await preflight_factory_spec(
        body,
        allow_local_sources=_allow_local_plugin_sources(),
        max_automations=get_config().service.factory_spec_max_automations,
        secrets=_plugin_secrets_for(request, user.user_id, user.org_id),
    )


async def _plugin_spec_trigger_and_keep_alive(
    requested_trigger: Any,
    requested_keep_alive: bool | None,
    runtime_fields: dict[str, Any],
    user: AuthenticatedUser,
    session: AsyncSession,
) -> tuple[Any, bool | None]:
    trigger = await _resolve_plugin_spec_trigger(
        requested_trigger=requested_trigger,
        manifest=runtime_fields["manifest"],
        plugin_config=runtime_fields["plugin_spec"]["config"],
        user=user,
        session=session,
    )
    await require_compatible_trigger(user.org_id, trigger.model_dump(), session)
    # The trigger may come from the manifest, so the rule is applied here
    # rather than on the request model.
    try:
        keep_alive = continue_conversation_keep_alive(trigger, requested_keep_alive)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return trigger, keep_alive


def _plugin_spec_automation(
    request: Request,
    user: AuthenticatedUser,
    runtime_fields: dict[str, Any],
    trigger: Any,
    *,
    state: ModelAutomationState,
    **fields: Any,
) -> Automation:
    return Automation(
        created_by_user_id=user.user_id,
        org_id=user.org_id,
        prompt=None,
        trigger=trigger.model_dump(),
        enabled=automation_state_enabled(state),
        state=state,
        telemetry_distinct_id=get_request_telemetry_context(
            request
        ).frontend_distinct_id,
        **{k: v for k, v in runtime_fields.items() if k != "manifest"},
        **fields,
    )


async def _installed_factory_spec(
    session: AsyncSession,
    user: AuthenticatedUser,
    identifier: str,
    plugin: FactoryPluginPreview,
) -> FactoryRow | None:
    """The factory already installed as ``identifier``, if any; 409 if it came
    from another plugin or commit."""
    existing = await session.scalar(
        select(FactoryRow).where(
            FactoryRow.org_id == user.org_id, FactoryRow.spec_identifier == identifier
        )
    )
    if existing is None:
        return None
    metadata = existing.spec_metadata or {}
    stored = metadata.get("factory_plugin") or {}
    same = (stored.get("repo_path"), stored.get("resolved_ref")) == (
        plugin.repo_path,
        plugin.resolved_ref,
    )
    if same and plugin.resolved_ref is None:
        # A local folder has no commit to compare.
        same = (
            stored.get("source") == plugin.source
            and metadata.get("manifest") == plugin.manifest.model_dump(mode="json")
            and existing.description == plugin.description
        )
    if same:
        return existing
    raise HTTPException(
        status.HTTP_409_CONFLICT,
        detail=(
            "Factory spec identifier is already installed from a different plugin "
            "or resolved commit; use the factory spec update flow instead"
        ),
    )


async def _factory_spec_install_response(
    session: AsyncSession, factory: FactoryRow
) -> FactorySpecInstallResponse:
    automations = (
        await session.scalars(
            select(Automation)
            .where(Automation.factory_id == factory.id, Automation.deleted_at.is_(None))
            .order_by(Automation.factory_spec_automation_key, Automation.id)
        )
    ).all()
    return FactorySpecInstallResponse(
        factory=Factory.from_factory(factory, len(automations)),
        automations=[AutomationResponse.model_validate(auto) for auto in automations],
    )


def _factory_metrics_metadata(
    preflight: FactorySpecPreflightResponse,
) -> FactoryMetrics | None:
    assert preflight.factory is not None
    return preflight.factory.manifest.metrics


async def _apply_factory_spec_outcome_keys(
    session: AsyncSession,
    factory: FactoryRow,
    outcome_keys: dict[str, dict[str, Any]],
) -> None:
    current = dict(factory.outcome_keys or {})
    for key, definition in outcome_keys.items():
        if current.get(key) == definition:
            continue
        key_changed_after_use = key in current and await factory_outcome_key_in_use(
            session, factory.id, key
        )
        if key_changed_after_use:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"Outcome key {key!r} is already in use",
            )
        current[key] = definition
    factory.outcome_keys = current


def _factory_spec_automation_metadata(
    *,
    factory_id: uuid.UUID,
    identifier: str,
    factory_plugin: FactorySpecPluginMetadata,
    factory_automation: FactoryAutomationPreview,
    provenance: dict[str, Any],
    trigger: Any,
) -> dict[str, Any]:
    return {
        "kind": "factory_spec_automation",
        "identifier": identifier,
        "factory_automation_key": factory_automation.id,
        "factory_id": str(factory_id),
        "factory_plugin": factory_plugin.model_dump(mode="json", exclude_none=True),
        **provenance,
        "trigger": trigger.model_dump(),
        "manifest": factory_automation.manifest.model_dump(mode="json"),
        # Compared by the next update preview, in the form preflight returns.
        "runtime": factory_automation.runtime.model_dump(mode="json"),
    }


async def _prepare_factory_spec_automation_runtime(
    *,
    member: FactoryAutomationPreview,
    request: Request,
    user: AuthenticatedUser,
    session: AsyncSession,
    existing: Automation | None = None,
) -> tuple[dict[str, Any], Any, bool | None]:
    """Automation fields of a preflighted factory automation, without fetching it again.

    ``existing`` is the automation the factory automation updates in place. While the
    manifest keeps its profile requirements, it keeps its model and agent
    profile as they are: the profile may be personal to the user it runs as,
    so the caller could not look it up, as for PATCH when the app server
    refuses the profile API.
    """
    plugin = AutomationPluginSource(
        source=member.plugin.source,
        repo_path=member.plugin.repo_path,
        ref=member.plugin.requested_ref,
    )
    installed = (
        (existing.factory_spec_metadata or {}).get("manifest") if existing else None
    )
    if (
        existing is not None
        and installed is not None
        and _profile_requirements_signature(member.manifest)
        == _profile_requirements_signature(
            AutomationPluginManifest.model_validate(installed)
        )
    ):
        runtime_fields = _plugin_runtime_fields(
            plugin=plugin,
            plugin_config=member.config,
            manifest=member.manifest,
            model=existing.model,
            agent_profile_id=existing.agent_profile_id,
            pinned_ref=member.plugin.resolved_ref,
            pinned_required_plugins=member.runtime.required_plugins,
        )
    else:
        try:
            runtime_fields = await _resolve_plugin_spec_runtime_fields(
                plugin=plugin,
                plugin_config=member.config,
                request=request,
                user=user,
                run_as_user_id=existing.user_id if existing else user.user_id,
                pin_ref=True,
                current_agent_profile_id=existing.agent_profile_id
                if existing
                else None,
                checked=(
                    member.config,
                    member.manifest,
                    member.plugin.resolved_ref,
                    member.runtime.required_plugins,
                ),
            )
        except HTTPException as exc:
            if existing is None or existing.user_id == user.user_id:
                raise
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                (
                    f"Factory automation {member.id} changes its profile requirements; "
                    f"agent profile could not be checked for you: {exc.detail}. "
                    "The user it runs as can update the factory instead."
                ),
            ) from exc
    trigger, keep_alive = await _plugin_spec_trigger_and_keep_alive(
        member.trigger, None, runtime_fields, user, session
    )
    return runtime_fields, trigger, keep_alive


def _factory_spec_managed_automation(
    request: Request,
    user: AuthenticatedUser,
    runtime_fields: dict[str, Any],
    trigger: Any,
    keep_alive: bool | None,
    *,
    member: FactoryAutomationPreview,
    factory_id: uuid.UUID,
    metadata: dict[str, Any],
) -> Automation:
    return _plugin_spec_automation(
        request,
        user,
        runtime_fields,
        trigger,
        id=uuid.uuid4(),
        state=model_automation_state(None, True),
        user_id=user.user_id,
        run_as_kind=AutomationRunAsKind.USER,
        visibility=AutomationVisibility.ORGANIZATION,
        name=member.manifest.name,
        description=member.manifest.description,
        preset_metadata={"preset_type": "plugin_spec", "factory_spec": True},
        factory_id=factory_id,
        factory_spec_automation_key=member.id,
        factory_spec_metadata=metadata,
        timeout=default_automation_timeout(None),
        keep_alive=keep_alive,
    )


def _factory_spec_not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Factory spec not found"
    )


async def _get_spec_managed_factory(
    session: AsyncSession,
    org_id: uuid.UUID,
    factory_id: uuid.UUID,
    *,
    lock: bool = False,
) -> FactoryRow:
    """The spec-managed factory, or 404. ``lock`` holds back other writers to
    it until the transaction ends: a row lock on PostgreSQL, and on SQLite,
    which has none, its single write lock."""
    try:
        if lock and using_sqlite():
            await lock_factory_for_assignment(session, org_id, factory_id)
        factory = await get_org_factory(
            session, org_id, factory_id, lock="update" if lock else None
        )
    except HTTPException as exc:
        raise _factory_spec_not_found() from exc
    if factory.spec_metadata is None:
        raise _factory_spec_not_found()
    return factory


async def _factory_spec_managed_automations(
    session: AsyncSession, factory: FactoryRow
) -> list[Automation]:
    rows = await session.scalars(
        select(Automation)
        .where(
            Automation.factory_id == factory.id,
            Automation.deleted_at.is_(None),
            Automation.factory_spec_automation_key.is_not(None),
            Automation.factory_spec_metadata.is_not(None),
        )
        .order_by(Automation.factory_spec_automation_key, Automation.id)
        # Read again after the lock: the rows may have changed since.
        .execution_options(populate_existing=True)
    )
    return list(rows)


def _by_factory_automation_key(automations: list[Automation]) -> dict[str, Automation]:
    return {
        automation.factory_spec_automation_key: automation
        for automation in automations
        if automation.factory_spec_automation_key is not None
    }


async def _preflight_factory_spec_update(
    factory: FactoryRow,
    body: FactorySpecUpdateRequest,
    request: Request,
    user: AuthenticatedUser,
) -> FactorySpecPreflightResponse:
    metadata = factory.spec_metadata or {}
    installed = metadata["factory_plugin"]
    plugin = body.plugin or FactoryPluginSource(
        source=installed["source"],
        repo_path=installed.get("repo_path"),
        ref=installed.get("requested_ref"),
    )
    inputs = body.inputs if body.inputs is not None else metadata.get("inputs", {})
    return await preflight_factory_spec(
        FactorySpecPreflightRequest(
            plugin=plugin,
            inputs=inputs,
            approved_secret_sources=body.approved_secret_sources,
        ),
        allow_local_sources=_allow_local_plugin_sources(),
        max_automations=get_config().service.factory_spec_max_automations,
        secrets=_plugin_secrets_for(request, user.user_id, user.org_id),
    )


_RUNTIME_LABELS = {
    "agent_profile": "agent profile",
    "llm_profile": "LLM profile",
    "required_tools": "tools",
    "required_mcp_servers": "MCP servers",
    "required_secrets": "secrets",
    "plugin_source_secrets": "plugin source secrets",
    "required_plugins": "secondary plugins",
}


def _runtime_warnings(
    member: FactoryAutomationPreview, installed: dict[str, Any] | None
) -> list[str]:
    """What a new factory automation needs, or what changed since ``installed``."""
    target = member.runtime.model_dump(mode="json")
    if installed is None:
        needs = [
            f"{label}: {', '.join(target[key])}"
            if isinstance(target[key], list)
            and all(isinstance(item, str) for item in target[key])
            else label
            for key, label in _RUNTIME_LABELS.items()
            if target[key]
        ]
        return [f"New automation requires: {', '.join(needs)}."] if needs else []
    changed = [
        label
        for key, label in _RUNTIME_LABELS.items()
        if installed.get(key) != target[key]
    ]
    if not changed:
        return []
    return [f"Runtime requirements will change: {', '.join(changed)}."]


def _change_source(plugin: dict[str, Any] | None) -> FactorySpecChangeSource | None:
    if not plugin:
        return None
    return FactorySpecChangeSource(
        source=plugin["source"],
        repo_path=plugin.get("repo_path"),
        requested_ref=plugin.get("requested_ref"),
        resolved_sha=plugin.get("resolved_ref"),
    )


_CHANGE_LABELS = {
    "requested_ref": "requested ref",
    "resolved_sha": "resolved commit",
    "rendered_config": "rendered config",
    "outcome_stream_name": "outcome stream name",
    "runtime_requirements": "runtime requirements",
}


def _factory_automation_change(
    factory_automation_key: str,
    automation: Automation | None,
    target: FactoryAutomationPreview | None,
) -> FactorySpecChangeEntry:
    if automation is None:
        assert target is not None
        return FactorySpecChangeEntry(
            type=FactorySpecChangeType.ADDED,
            factory_automation_key=factory_automation_key,
            destructive=False,
            message=(
                f"Automation {factory_automation_key} will be created in this factory."
            ),
            after=_change_source(target.plugin.model_dump()),
            changed_fields=["source", "rendered_config", "trigger"],
            warnings=_runtime_warnings(target, None),
        )
    metadata = automation.factory_spec_metadata or {}
    before = _change_source(metadata.get("plugin"))
    if target is None:
        return FactorySpecChangeEntry(
            type=FactorySpecChangeType.REMOVED,
            factory_automation_key=factory_automation_key,
            destructive=True,
            message=(
                f"Automation {factory_automation_key} is no longer declared "
                "and will be removed from this factory."
            ),
            before=before,
            changed_fields=["removed"],
        )
    after = _change_source(target.plugin.model_dump())
    changed = (
        [
            field
            for field in ("source", "repo_path", "requested_ref", "resolved_sha")
            if getattr(before, field) != getattr(after, field)
        ]
        if before is not None
        else ["source"]
    )
    destructive = bool({"source", "repo_path"} & set(changed))
    if metadata.get("config") != target.config:
        changed.append("rendered_config")
    target_trigger = target.trigger.model_dump() if target.trigger else None
    if metadata.get("trigger") != target_trigger:
        changed.append("trigger")
    if automation.outcome_stream_name != target.manifest.outcome_stream_name:
        changed.append("outcome_stream_name")
    # Members installed before the runtime was recorded have nothing to compare.
    installed_runtime = metadata.get("runtime")
    warnings = (
        _runtime_warnings(target, installed_runtime)
        if installed_runtime is not None
        else []
    )
    if warnings:
        changed.append("runtime_requirements")
    if not changed:
        message = f"Automation {factory_automation_key} is unchanged."
    elif destructive:
        message = (
            f"Automation {factory_automation_key} changes plugin identity "
            "and will be recreated after destructive confirmation."
        )
    else:
        labels = ", ".join(_CHANGE_LABELS.get(field, field) for field in changed)
        message = f"Automation {factory_automation_key} will update {labels}."
    return FactorySpecChangeEntry(
        type=FactorySpecChangeType.UPDATED
        if changed
        else FactorySpecChangeType.UNCHANGED,
        factory_automation_key=factory_automation_key,
        destructive=destructive,
        message=message,
        before=before,
        after=after,
        changed_fields=changed,
        warnings=warnings,
    )


def _build_factory_spec_update_preview(
    current_automations: list[Automation],
    preflight: FactorySpecPreflightResponse,
) -> FactorySpecUpdatePreviewResponse:
    if not preflight.valid:
        return FactorySpecUpdatePreviewResponse(
            valid=False,
            errors=preflight.errors,
            factory=preflight.factory,
            inputs=preflight.inputs,
        )
    current_by_id = _by_factory_automation_key(current_automations)
    target_by_id = {automation.id: automation for automation in preflight.automations}
    changes = [
        _factory_automation_change(
            factory_automation_key,
            current_by_id.get(factory_automation_key),
            target_by_id.get(factory_automation_key),
        )
        for factory_automation_key in sorted(current_by_id.keys() | target_by_id.keys())
    ]
    counts = Counter(change.type for change in changes)
    # Ties a confirmation to these changes of these rows.
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "changes": [change.model_dump(mode="json") for change in changes],
                "automations": [str(row.id) for row in current_automations],
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    return FactorySpecUpdatePreviewResponse(
        valid=True,
        summary=FactorySpecChangeSummary(
            added=counts[FactorySpecChangeType.ADDED],
            updated=counts[FactorySpecChangeType.UPDATED],
            removed=counts[FactorySpecChangeType.REMOVED],
            unchanged=counts[FactorySpecChangeType.UNCHANGED],
            destructive=sum(change.destructive for change in changes),
            warnings=sum(len(change.warnings) for change in changes),
        ),
        changes=changes,
        factory=preflight.factory,
        inputs=preflight.inputs,
        fingerprint=fingerprint,
    )


def _require_applicable_update(
    preview: FactorySpecUpdatePreviewResponse,
    *,
    fingerprint: str | None,
    confirm_destructive: bool,
) -> None:
    if not preview.valid:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "Factory spec update preflight failed",
                "preview": preview.model_dump(mode="json"),
                "errors": [error.model_dump() for error in preview.errors],
            },
        )
    if fingerprint is not None and fingerprint != preview.fingerprint:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "message": "The factory spec update changed since it was previewed",
                "preview": preview.model_dump(mode="json"),
            },
        )
    if preview.summary.destructive and not confirm_destructive:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "message": "Factory spec update contains destructive changes",
                "preview": preview.model_dump(mode="json"),
            },
        )


async def _soft_delete_factory_spec_automation(
    session: AsyncSession, automation: Automation
) -> None:
    await _soft_delete_automation(
        session,
        automation,
        reason="factory_spec_delete",
        detail_source="factory_spec",
        skip_reason="Automation removed by factory spec update",
    )


@router.post(
    "/factory-spec/{factory_id}/update/preflight",
    response_model=FactorySpecUpdatePreviewResponse,
)
async def preflight_factory_spec_update_endpoint(
    factory_id: uuid.UUID,
    body: FactorySpecUpdateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FactorySpecUpdatePreviewResponse:
    if "manage_automations" not in user.permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins and owners can update spec-managed factories",
        )
    factory = await _get_spec_managed_factory(session, user.org_id, factory_id)
    preflight = await _preflight_factory_spec_update(factory, body, request, user)
    return _build_factory_spec_update_preview(
        await _factory_spec_managed_automations(session, factory), preflight
    )


@router.post(
    "/factory-spec/{factory_id}/update",
    response_model=FactorySpecInstallResponse,
)
async def update_factory_spec_instance(
    factory_id: uuid.UUID,
    body: FactorySpecUpdateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_automation_creator),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FactorySpecInstallResponse:
    """Apply an update. Git and profile lookups run before the factory is
    locked; factory automations are then read again. A concurrent change returns
    409 with the new preview."""
    require_run_as_permission(
        user, "Only admins and owners can update spec-managed factories"
    )
    factory = await _get_spec_managed_factory(session, user.org_id, factory_id)
    preflight = await _preflight_factory_spec_update(factory, body, request, user)
    current = await _factory_spec_managed_automations(session, factory)
    preview = _build_factory_spec_update_preview(current, preflight)
    _require_applicable_update(
        preview,
        fingerprint=body.fingerprint,
        confirm_destructive=body.confirm_destructive,
    )
    assert preflight.factory is not None
    current_by_id = _by_factory_automation_key(current)
    kept = {
        change.factory_automation_key
        for change in preview.changes
        if change.type
        in {FactorySpecChangeType.UPDATED, FactorySpecChangeType.UNCHANGED}
        and not change.destructive
    }
    prepared: dict[str, tuple[dict[str, Any], Any, bool | None]] = {}
    for automation in preflight.automations:
        prepared[automation.id] = await _prepare_factory_spec_automation_runtime(
            member=automation,
            request=request,
            user=user,
            session=session,
            existing=current_by_id[automation.id] if automation.id in kept else None,
        )

    factory = await _get_spec_managed_factory(
        session, user.org_id, factory_id, lock=True
    )
    current = await _factory_spec_managed_automations(session, factory)
    _require_applicable_update(
        _build_factory_spec_update_preview(current, preflight),
        fingerprint=preview.fingerprint,
        confirm_destructive=body.confirm_destructive,
    )

    identifier = factory.spec_identifier or str(factory.id)
    factory_plugin = FactorySpecPluginMetadata.model_validate(
        preflight.factory.model_dump(
            include={"source", "repo_path", "requested_ref", "resolved_ref"}
        )
    )
    templates = {
        automation.id: automation.config_template
        for automation in preflight.factory.manifest.automations
    }
    target_by_id = {automation.id: automation for automation in preflight.automations}
    touched: list[Automation] = []
    factory_automations: list[FactorySpecAutomationMetadata] = []
    for change in preview.changes:
        automation = current_by_id.get(change.factory_automation_key)
        if automation is not None and (
            change.type == FactorySpecChangeType.REMOVED or change.destructive
        ):
            await _soft_delete_factory_spec_automation(session, automation)
            touched.append(automation)
            automation = None
        target = target_by_id.get(change.factory_automation_key)
        if target is None:
            continue
        runtime_fields, trigger, keep_alive = prepared[target.id]
        target_plugin = FactorySpecAutomationPluginMetadata.model_validate(
            target.plugin.model_dump()
        )
        provenance = {
            "plugin": target_plugin.model_dump(mode="json", exclude_none=True),
            "config_template": templates[target.id],
            "config": target.config,
        }
        metadata = _factory_spec_automation_metadata(
            factory_id=factory.id,
            identifier=identifier,
            factory_plugin=factory_plugin,
            factory_automation=target,
            provenance=provenance,
            trigger=trigger,
        )
        if automation is None:
            automation = _factory_spec_managed_automation(
                request,
                user,
                runtime_fields,
                trigger,
                keep_alive,
                member=target,
                factory_id=factory.id,
                metadata=metadata,
            )
            session.add(automation)
        else:
            for field, value in runtime_fields.items():
                if field != "manifest":
                    setattr(automation, field, value)
            automation.name = target.manifest.name
            automation.description = target.manifest.description
            automation.trigger = trigger.model_dump()
            automation.keep_alive = keep_alive
            automation.factory_spec_metadata = metadata
        touched.append(automation)
        factory_automations.append(
            FactorySpecAutomationMetadata(
                factory_automation_key=target.id,
                automation_id=automation.id,
                plugin=target_plugin,
                config_template=templates[target.id],
                config=target.config,
            )
        )

    factory.description = preflight.factory.description
    await _apply_factory_spec_outcome_keys(
        session, factory, collect_factory_outcome_keys(preflight.automations)
    )
    metrics = _factory_metrics_metadata(preflight)
    spec_metadata = FactorySpecMetadata(
        kind="factory_spec",
        identifier=identifier,
        factory_plugin=factory_plugin,
        inputs=preflight.inputs,
        manifest=preflight.factory.manifest.model_dump(mode="json"),
        automations=factory_automations,
        metrics=metrics,
    )
    factory.spec_metadata = spec_metadata.model_dump(mode="json", exclude_none=True)
    await session.flush()
    await sweep_removed_cards(session, factory)
    for automation in touched:
        await mark_git_sync_dirty(session, automation)
    return await _factory_spec_install_response(session, factory)


@router.delete(
    "/factory-spec/{factory_id}",
    response_model=FactorySpecDeleteResponse,
)
async def delete_factory_spec_instance(
    factory_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(require_automation_creator),
    session: AsyncSession = Depends(get_session, scope="function"),
    client: Any = Depends(get_http_client),
) -> FactorySpecDeleteResponse:
    """Archive spec-created automations, detach automations, delete factory."""
    require_run_as_permission(
        user, "Only admins and owners can delete spec-managed factories"
    )
    factory = await _get_spec_managed_factory(
        session, user.org_id, factory_id, lock=True
    )
    # Include archived factory automations so every detach reaches the audit log.
    rows = list(
        await session.scalars(
            select(Automation).where(Automation.factory_id == factory.id)
        )
    )
    live = [automation for automation in rows if automation.deleted_at is None]
    managed = [a for a in live if is_factory_spec_managed_automation(a)]
    preserved = [a for a in live if not is_factory_spec_managed_automation(a)]
    for automation in managed:
        await _soft_delete_factory_spec_automation(session, automation)
    for automation in rows:
        automation.factory_id = None
    await session.flush()
    await session.execute(
        delete(FactoryRow)
        .where(FactoryRow.id == factory.id)
        .execution_options(synchronize_session=False)
    )
    await session.flush()
    for automation in live:
        await mark_git_sync_dirty(session, automation)
    background_tasks.add_task(notify_factory_deleted, client, user.org_id, factory_id)
    return FactorySpecDeleteResponse(
        factory_id=str(factory_id),
        deleted_automation_ids=[str(automation.id) for automation in managed],
        preserved_automation_ids=[str(automation.id) for automation in preserved],
    )


@router.post(
    "/factory-spec",
    status_code=status.HTTP_201_CREATED,
    response_model=FactorySpecInstallResponse,
)
async def install_factory_spec(
    body: FactorySpecInstallRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_automation_creator),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> FactorySpecInstallResponse:
    """Install a spec-managed factory and all factory automations."""
    require_run_as_permission(
        user, "Only admins and owners can install spec-managed factories"
    )
    preflight = await preflight_factory_spec(
        body,
        allow_local_sources=_allow_local_plugin_sources(),
        max_automations=get_config().service.factory_spec_max_automations,
        secrets=_plugin_secrets_for(request, user.user_id, user.org_id),
    )
    if not preflight.valid or preflight.factory is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "Factory spec preflight failed",
                "errors": [error.model_dump() for error in preflight.errors],
            },
        )

    plugin = preflight.factory
    existing = await _installed_factory_spec(session, user, body.identifier, plugin)
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return await _factory_spec_install_response(session, existing)

    factory_plugin = FactorySpecPluginMetadata.model_validate(
        preflight.factory.model_dump(
            include={"source", "repo_path", "requested_ref", "resolved_ref"}
        )
    )
    templates = {
        automation.id: automation.config_template
        for automation in plugin.manifest.automations
    }
    factory_id = uuid.uuid4()
    automations: list[Automation] = []
    factory_automations: list[FactorySpecAutomationMetadata] = []
    for factory_automation in preflight.automations:
        (
            runtime_fields,
            trigger,
            keep_alive,
        ) = await _prepare_factory_spec_automation_runtime(
            member=factory_automation,
            request=request,
            user=user,
            session=session,
        )
        factory_automation_plugin = FactorySpecAutomationPluginMetadata.model_validate(
            factory_automation.plugin.model_dump()
        )
        provenance = {
            "plugin": factory_automation_plugin.model_dump(
                mode="json", exclude_none=True
            ),
            "config_template": templates[factory_automation.id],
            "config": factory_automation.config,
        }
        automation = _factory_spec_managed_automation(
            request,
            user,
            runtime_fields,
            trigger,
            keep_alive,
            member=factory_automation,
            factory_id=factory_id,
            metadata=_factory_spec_automation_metadata(
                factory_id=factory_id,
                identifier=body.identifier,
                factory_plugin=factory_plugin,
                factory_automation=factory_automation,
                provenance=provenance,
                trigger=trigger,
            ),
        )
        automations.append(automation)
        factory_automations.append(
            FactorySpecAutomationMetadata(
                factory_automation_key=factory_automation.id,
                automation_id=automation.id,
                plugin=factory_automation_plugin,
                config_template=templates[factory_automation.id],
                config=factory_automation.config,
            )
        )

    metrics = _factory_metrics_metadata(preflight)
    spec_metadata = FactorySpecMetadata(
        kind="factory_spec",
        identifier=body.identifier,
        factory_plugin=factory_plugin,
        inputs=preflight.inputs,
        manifest=plugin.manifest.model_dump(mode="json"),
        automations=factory_automations,
        metrics=metrics,
    )
    factory = FactoryRow(
        id=factory_id,
        org_id=user.org_id,
        name=body.name,
        description=preflight.factory.description,
        spec_identifier=body.identifier,
        outcome_keys=collect_factory_outcome_keys(preflight.automations),
        spec_metadata=spec_metadata.model_dump(mode="json", exclude_none=True),
    )
    session.add(factory)
    try:
        await session.flush()
    except IntegrityError:
        # Another request installed the same identifier first.
        await session.rollback()
        existing = await _installed_factory_spec(session, user, body.identifier, plugin)
        if existing is None:
            raise
        response.status_code = status.HTTP_200_OK
        return await _factory_spec_install_response(session, existing)

    existing_automation_count = await session.scalar(
        select(func.count())
        .select_from(Automation)
        .where(Automation.org_id == user.org_id)
    )
    session.add_all(automations)
    await session.flush()
    await session.refresh(factory)

    telemetry_events: list[tuple[Automation, dict[str, Any]]] = []
    for index, automation in enumerate(automations):
        await session.refresh(automation)
        await mark_git_sync_dirty(session, automation)
        telemetry_events.append(
            (
                automation,
                {
                    "creation_path": "factory_spec",
                    "factory_spec_identifier": body.identifier,
                    "factory_spec_automation_key": (
                        automation.factory_spec_automation_key
                    ),
                    "automation_name": automation.name,
                    "is_first_automation_in_org": (
                        (existing_automation_count or 0) == 0 and index == 0
                    ),
                },
            )
        )

    install_response = await _factory_spec_install_response(session, factory)
    await session.commit()

    for automation, properties in telemetry_events:
        await capture_automation_event(
            automation_created_event(),
            request=request,
            user=user,
            automation=automation,
            properties=properties,
        )
    return install_response


def _allow_local_plugin_sources() -> bool:
    return get_config().service.is_local_mode


def _plugin_secrets_for(
    request: Request, user_id: uuid.UUID, org_id: uuid.UUID
) -> PluginSecretLookup:
    """Secrets for a preflight of the plugins of an automation that runs as
    ``user_id`` in ``org_id``: a private source names its credential with a
    ``${NAME}`` placeholder, resolved for that identity."""
    return preflight_secret_lookup(
        get_http_client(request), user_id=user_id, org_id=org_id
    )


async def _fetch_validated_plugin_manifest(
    plugin: AutomationPluginSource,
    plugin_config: dict[str, Any] | None,
    secrets: PluginSecretLookup,
) -> tuple[dict[str, Any], Any, str | None, list[dict[str, Any]]]:
    """Preflight a plugin.

    Returns its config, manifest, resolved commit SHA and the preflighted
    secondary plugins (each with its own ``resolved_ref``).
    """
    allow_local_sources = _allow_local_plugin_sources()
    try:
        resolved_ref, manifest = preflight_manifest(
            plugin,
            allow_local_sources=allow_local_sources,
            secrets=await secrets(plugin_secret_names([plugin])),
        )
        required_plugins = validate_required_plugins(
            manifest.runtime.plugins,
            allow_local_sources=allow_local_sources,
            secrets=await secrets(plugin_secret_names(manifest.runtime.plugins)),
        )
        resolved_config = validate_plugin_config(manifest, plugin_config)
    except PluginSpecError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    return resolved_config, manifest, resolved_ref, required_plugins


def _profile_requirements_signature(manifest: Any) -> dict[str, Any]:
    agent_profile = manifest.runtime.agent_profile
    llm_profile = manifest.runtime.llm_profile
    return {
        "agent_profile": agent_profile.model_dump(exclude_none=True)
        if agent_profile is not None
        else None,
        "llm_profile": llm_profile.model_dump(exclude_none=True)
        if llm_profile is not None
        else None,
    }


def _plugin_runtime_fields(
    *,
    plugin: AutomationPluginSource,
    plugin_config: dict[str, Any],
    manifest: Any,
    model: str | None,
    agent_profile_id: uuid.UUID | None,
    pinned_ref: str | None = None,
    pinned_required_plugins: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Automation fields derived from a plugin spec.

    ``pinned_ref`` (the resolved commit SHA) replaces the plugin's ref in the
    stored spec, so every run fetches exactly that commit.
    ``pinned_required_plugins`` (the preflighted secondary plugins) is stored
    with each ref replaced by its resolved SHA; runs fetch those instead of
    re-resolving the manifest's secondary plugins.
    """
    if pinned_ref:
        plugin = plugin.model_copy(update={"ref": pinned_ref})
    pins: dict[str, Any] = {}
    if pinned_required_plugins is not None:
        pins["required_plugins"] = [
            {
                **{k: v for k, v in item.items() if k != "resolved_ref"},
                **({"ref": item["resolved_ref"]} if item.get("resolved_ref") else {}),
            }
            for item in pinned_required_plugins
        ]
    return {
        "plugin_spec": {
            "plugin": plugin.model_dump(exclude_none=True),
            "config": plugin_config,
            **pins,
        },
        "outcome_stream_name": manifest.outcome_stream_name,
        "manifest": manifest,
        "model": model,
        "agent_profile_id": agent_profile_id,
        "tarball_path": "plugin-spec://runtime",
        "setup_script_path": setup_script_for_manifest(manifest),
        "entrypoint": entrypoint_for_manifest(manifest),
    }


async def _resolve_plugin_spec_trigger(
    *,
    requested_trigger: Any,
    manifest: Any,
    plugin_config: dict[str, Any],
    user: AuthenticatedUser,
    session: AsyncSession,
) -> Any:
    try:
        trigger = requested_trigger or resolve_suggested_trigger(
            manifest, plugin_config
        )
    except PluginSpecError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    if trigger is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Plugin automation requires a trigger or manifest suggested_trigger",
        )
    if (
        isinstance(trigger, EventTrigger)
        and not is_builtin_source(trigger.source)
        and not await is_event_source_configured(trigger.source, user.org_id, session)
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Event source `{trigger.source}` is not configured",
        )
    return trigger


async def _resolve_plugin_spec_runtime_fields(
    *,
    plugin: AutomationPluginSource,
    plugin_config: dict[str, Any] | None,
    request: Request,
    user: AuthenticatedUser,
    run_as_user_id: uuid.UUID,
    pin_ref: bool = False,
    agent_profile_id: uuid.UUID | None = None,
    current_agent_profile_id: uuid.UUID | None = None,
    checked: tuple[dict[str, Any], Any, str | None, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Validate a plugin spec and return automation fields derived from it.

    ``checked`` is the result of an earlier ``_fetch_validated_plugin_manifest``,
    so the plugin is not fetched again.

    ``pin_ref`` stores the resolved commit SHA as the plugin ref, for an
    automation that runs as a service account: a moving branch or tag would
    let anyone who can push to the plugin repo change code that runs as the
    service account, with no edit visible here. The manifest's secondary
    plugins are pinned the same way.

    A private source is fetched with the secrets of ``run_as_user_id``, the
    identity every run uses.
    """
    (
        plugin_config,
        manifest,
        resolved_ref,
        required_plugins,
    ) = checked or await _fetch_validated_plugin_manifest(
        plugin,
        plugin_config,
        _plugin_secrets_for(request, run_as_user_id, user.org_id),
    )

    agent_profile_requirement = manifest.runtime.agent_profile
    if agent_profile_requirement is None:
        if agent_profile_id is not None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "This plugin does not run on an agent profile",
            )
    elif agent_profile_id is None:
        agent_profile_id = current_agent_profile_id
    agent_profile_name = (
        agent_profile_requirement.default_name
        if agent_profile_requirement is not None and agent_profile_id is None
        else None
    )
    has_agent_profile = agent_profile_id is not None or bool(agent_profile_name)
    if (
        agent_profile_requirement is not None
        and agent_profile_requirement.required
        and not has_agent_profile
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Plugin automation requires an agent profile selection",
        )

    if has_agent_profile:
        model = None
    else:
        llm_default = (
            manifest.runtime.llm_profile.default_name
            if manifest.runtime.llm_profile is not None
            else None
        )
        if manifest.runtime.llm_profile is not None and (
            manifest.runtime.llm_profile.required and not llm_default
        ):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Plugin automation requires an LLM profile",
            )
        model = (
            resolve_model_profile_for_user(llm_default, user) if llm_default else None
        )

    agent_profile_id = await validate_agent_profile_allowlists(
        agent_profile_id,
        agent_profile_name,
        agent_profile_requirement.allowed_tools
        if agent_profile_requirement is not None
        else None,
        request,
        user,
        allowed_mcp_server_refs=agent_profile_requirement.allowed_mcp_server_refs
        if agent_profile_requirement is not None
        else None,
        allowed_secret_refs=agent_profile_requirement.allowed_secret_refs
        if agent_profile_requirement is not None
        else None,
    )

    return _plugin_runtime_fields(
        plugin=plugin,
        plugin_config=plugin_config,
        manifest=manifest,
        model=model,
        agent_profile_id=agent_profile_id,
        pinned_ref=resolved_ref if pin_ref else None,
        pinned_required_plugins=required_plugins if pin_ref else None,
    )


async def _resolve_plugin_spec_update_fields_reusing_existing_profiles(
    *,
    plugin: AutomationPluginSource,
    automation: Automation,
    secrets: PluginSecretLookup = no_plugin_secrets,
    plugin_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a plugin update without rereading agent profile details.

    This fallback supports Bearer API-key clients when the OpenHands app server
    accepts the key for `/users/me` but refuses the agent-profile API. It is safe
    only when the new manifest keeps the same profile requirements as the
    existing plugin spec; otherwise the selected profile must be revalidated.
    """
    existing_plugin_spec = automation.plugin_spec
    old_plugin_payload = (
        existing_plugin_spec.get("plugin")
        if isinstance(existing_plugin_spec, dict)
        else None
    )
    if not isinstance(existing_plugin_spec, dict) or not isinstance(
        old_plugin_payload, dict
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Existing plugin-spec automation is missing plugin source metadata",
        )
    existing_config = existing_plugin_spec.get("config")
    requested_config = plugin_config if plugin_config is not None else existing_config
    old_plugin = AutomationPluginSource.model_validate(old_plugin_payload)
    (
        _old_config,
        old_manifest,
        _old_ref,
        _old_required,
    ) = await _fetch_validated_plugin_manifest(old_plugin, existing_config, secrets)
    (
        plugin_config,
        manifest,
        resolved_ref,
        required_plugins,
    ) = await _fetch_validated_plugin_manifest(plugin, requested_config, secrets)
    if _profile_requirements_signature(manifest) != _profile_requirements_signature(
        old_manifest
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            (
                "OpenHands API refused the request for agent profiles, and the "
                "new plugin manifest changes profile requirements"
            ),
        )
    runs_as_service = automation.run_as_kind == AutomationRunAsKind.SERVICE
    return _plugin_runtime_fields(
        plugin=plugin,
        plugin_config=plugin_config,
        manifest=manifest,
        model=automation.model,
        agent_profile_id=automation.agent_profile_id,
        pinned_ref=resolved_ref if runs_as_service else None,
        pinned_required_plugins=required_plugins if runs_as_service else None,
    )


@router.get("")
async def list_automations(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    created_by: Literal["me", "others"] | None = Query(default=None),
    tag: str | None = Query(
        default=None, description="Only automations carrying this tag"
    ),
    run_as_user_id: uuid.UUID | None = Query(
        default=None,
        description=(
            "Only automations that run as this user or service account id. "
            "Narrows the caller's org listing; it never reaches other orgs."
        ),
    ),
    factory_id: uuid.UUID | None = Query(
        default=None, description="Only automations in this factory"
    ),
    in_factory: bool | None = Query(
        default=None,
        description=(
            "True: only automations in a factory. False: only automations in "
            "no factory. Omitted: both."
        ),
    ),
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationListResponse:
    """List the caller's org's automations that the caller may see.

    Excludes soft-deleted automations, and private ones of other members (see
    ``visible_to``).
    """
    base_query = select(Automation).where(
        visible_to(user),
        Automation.deleted_at.is_(None),
    )
    # The creator, not the run-as identity: an automation the caller created to
    # run as a service account is still "me".
    if created_by == "me":
        base_query = base_query.where(Automation.created_by_user_id == user.user_id)
    elif created_by == "others":
        base_query = base_query.where(Automation.created_by_user_id != user.user_id)
    if tag is not None:
        try:
            base_query = base_query.where(has_tag(normalize_tag(tag)))
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
    if run_as_user_id is not None:
        base_query = base_query.where(Automation.user_id == run_as_user_id)
    if factory_id is not None:
        base_query = base_query.where(Automation.factory_id == factory_id)
    if in_factory is True:
        base_query = base_query.where(Automation.factory_id.is_not(None))
    elif in_factory is False:
        base_query = base_query.where(Automation.factory_id.is_(None))

    count_result = await session.execute(
        select(func.count()).select_from(base_query.subquery())
    )
    total = count_result.scalar() or 0

    # id breaks created_at ties (e.g. one Git Sync import), so offset pages
    # keep one order across requests.
    result = await session.execute(
        base_query.order_by(Automation.created_at.desc(), Automation.id.desc())
        .offset(offset)
        .limit(limit)
    )
    automations = result.scalars().all()

    return AutomationListResponse(
        automations=[AutomationResponse.model_validate(a) for a in automations],
        total=total,
    )


# Before /{automation_id}, which would otherwise take "tags" as an id.
@router.get("/tags")
async def list_automation_tags(
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationTagsResponse:
    """Tags on the live automations the caller may see, most-used first."""
    counts = await count_org_tags(session, user)
    return AutomationTagsResponse(
        tags=[AutomationTagCount(tag=tag, count=count) for tag, count in counts]
    )


@router.get("/{automation_id}")
async def get_automation(
    automation_id: uuid.UUID,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationResponse:
    """Get a single automation by ID."""
    auto = await _get_org_automation(session, automation_id, user)
    return AutomationResponse.model_validate(auto)


@router.patch("/{automation_id}")
async def update_automation(
    automation_id: uuid.UUID,
    body: UpdateAutomationRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationResponse:
    """Partially update an automation.

    Admins and owners may edit and turn on or off any automation in their org;
    members only those they created (see ``_assert_can_manage``). An edit never
    changes who the automation runs as: it keeps running as ``user_id``.
    """
    auto = await _get_org_automation(session, automation_id, user)
    await _assert_can_manage(auto, user)
    update_data = body.model_dump(exclude_unset=True)
    # Pool membership is local operational configuration, handled separately: an
    # unchanged assignment is not written and needs no extra permission.
    pool_requested = "concurrency_pool_id" in update_data
    requested_pool_id = update_data.pop("concurrency_pool_id", None)
    pool_changing = pool_requested and requested_pool_id != auto.concurrency_pool_id
    assert_direct_automation_edit_allowed(auto)
    # Membership gives an automation access to its factory's data, so the creator
    # exception of _assert_can_manage does not extend to editing what it runs.
    if auto.factory_id is not None and "manage_automations" not in user.permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only admins and owners can edit an automation in a factory",
        )

    if (
        update_data.get("visibility") == AutomationVisibility.PRIVATE
        and auto.run_as_kind == AutomationRunAsKind.SERVICE
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, PRIVATE_SERVICE_ACCOUNT_ERROR
        )
    if (
        update_data.get("all_hands_mode") is True
        and auto.run_as_kind != AutomationRunAsKind.SERVICE
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ALL_HANDS_NEEDS_SERVICE_ACCOUNT_ERROR,
        )
    # Only a new value is checked, like tarball_path below: resending the stored
    # factory grants nothing.
    factory_changing = (
        "factory_id" in update_data and update_data["factory_id"] != auto.factory_id
    )
    if factory_changing:
        await authorize_factory_change(session, user, update_data["factory_id"])
        # The hidden test-run automation of a draft must stay out of factories:
        # it would hold the factory open and receive its run token.
        if auto.state == ModelAutomationState.DRAFT:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A draft automation cannot change its factory",
            )
    if pool_changing:
        await authorize_pool_change(session, user, requested_pool_id)
        # The hidden test-run automation of a draft holds the pool its test runs
        # consume; reassigning it goes through the draft API, not a direct PATCH.
        if auto.state == ModelAutomationState.DRAFT:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A draft automation cannot change its concurrency pool",
            )
    if auto.plugin_spec is not None and update_data.get("outcome_parsers") is not None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "A plugin-spec automation takes its outcomes from the plugin manifest, "
            "not outcome_parsers",
        )
    if "outcome_parsers" in update_data or factory_changing:
        parser_factory_id = update_data.get("factory_id", auto.factory_id)
        if parser_factory_id is not None or not factory_changing:
            await validate_parser_registry(
                session,
                user.org_id,
                parser_factory_id,
                update_data.get("outcome_parsers", auto.outcome_parsers),
            )
    # Same ownership check as create. Only a new value is checked: resending the
    # stored path cannot grant anything the row does not already have, and that
    # upload need not be owned by the editor or still be live.
    requested_tarball_path = update_data.get("tarball_path")
    if (
        requested_tarball_path is not None
        and requested_tarball_path != auto.tarball_path
    ):
        await validate_tarball_path(
            tarball_path=requested_tarball_path,
            user_id=user.user_id,
            org_id=user.org_id,
            session=session,
        )
        # Validated against the caller above; the identity the automation runs
        # as owns it from now on, so an admin editing a teammate's automation
        # cannot delete the upload from under it.
        await assign_upload_to_run_as(
            session,
            requested_tarball_path,
            user.org_id,
            ResolvedRunAs(auto.user_id, auto.run_as_kind),
            automation_id=auto.id,
        )
    # Repositories are not a column: a preset bakes them into its tarball and
    # records them in preset_metadata, so they are applied with the prompt below.
    repos_requested = "repos" in update_data
    update_data.pop("repos", None)
    if repos_requested and (auto.preset_metadata or {}).get("preset_type") not in (
        "prompt",
        "plugin",
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Only prompt and plugin preset automations can update repos",
        )
    config_requested = "config" in update_data
    requested_config = update_data.pop("config", None)
    if config_requested:
        if requested_config is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "config cannot be null"
            )
        if not auto.plugin_spec or auto.tarball_path != "plugin-spec://runtime":
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Only plugin-spec automations can update config",
            )
    plugin_update_requested = "plugin" in update_data
    if plugin_update_requested:
        if update_data["plugin"] is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "plugin cannot be null",
            )
        if not auto.plugin_spec or auto.tarball_path != "plugin-spec://runtime":
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Only plugin-spec automations can update plugin source",
            )
    if plugin_update_requested or config_requested:
        runtime_overrides = sorted(
            set(update_data)
            & {
                "agent_profile_id",
                "model",
                "prompt",
                "tarball_path",
                "setup_script_path",
                "entrypoint",
            }
        )
        if runtime_overrides:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                (
                    "Plugin-spec automations derive runtime fields from the "
                    "plugin manifest; remove: " + ", ".join(runtime_overrides)
                ),
            )
    if plugin_update_requested:
        assert auto.plugin_spec is not None
        plugin_source = AutomationPluginSource.model_validate(update_data.pop("plugin"))
        try:
            plugin_runtime_fields = await _resolve_plugin_spec_runtime_fields(
                plugin=plugin_source,
                plugin_config=requested_config
                if config_requested
                else auto.plugin_spec.get("config"),
                request=request,
                user=user,
                run_as_user_id=auto.user_id,
                pin_ref=auto.run_as_kind == AutomationRunAsKind.SERVICE,
                current_agent_profile_id=auto.agent_profile_id,
            )
        except HTTPException as exc:
            if (
                exc.status_code
                not in (
                    status.HTTP_401_UNAUTHORIZED,
                    status.HTTP_403_FORBIDDEN,
                )
                or exc.detail != "OpenHands API refused the request for agent profiles"
            ):
                raise
            plugin_runtime_fields = (
                await _resolve_plugin_spec_update_fields_reusing_existing_profiles(
                    plugin=plugin_source,
                    automation=auto,
                    secrets=_plugin_secrets_for(request, auto.user_id, auto.org_id),
                    plugin_config=requested_config if config_requested else None,
                )
            )
        plugin_runtime_fields.pop("manifest", None)
        update_data.update(plugin_runtime_fields)
    elif config_requested:
        assert auto.plugin_spec is not None
        plugin_source = AutomationPluginSource.model_validate(
            auto.plugin_spec["plugin"]
        )
        resolved_config, manifest, _, _ = await _fetch_validated_plugin_manifest(
            plugin_source,
            requested_config,
            _plugin_secrets_for(request, auto.user_id, auto.org_id),
        )
        # A config edit must not repin code or change the selected profiles.
        update_data["plugin_spec"] = {**auto.plugin_spec, "config": resolved_config}
        update_data["outcome_stream_name"] = manifest.outcome_stream_name

    # Handle trigger field mapping (only if trigger has a real value)
    if body.trigger is not None:
        update_data["trigger"] = body.trigger.model_dump()

    requested_state = update_data.pop("state", None)
    if requested_state is not None:
        state = model_automation_state(
            requested_state, update_data.get("enabled", auto.enabled)
        )
        if (
            state == ModelAutomationState.DRAFT
            and auto.state != ModelAutomationState.DRAFT
        ):
            raise HTTPException(
                status_code=400,
                detail="Existing automations cannot be moved to draft state",
            )
        update_data["state"] = state
        update_data["enabled"] = automation_state_enabled(state)
    elif "enabled" in update_data:
        update_data["state"] = model_automation_state(None, update_data["enabled"])

    if auto.state == ModelAutomationState.DRAFT and (
        "state" in update_data or "enabled" in update_data
    ):
        await _assert_normal_api_can_use_draft_artifact(session, auto)
    elif update_data.get("enabled") is True:
        await _assert_normal_api_can_use_draft_artifact(session, auto)

    # Same rule CreateAutomationRequest enforces, applied to the merged view:
    # either half of the pair can arrive alone in a partial update.
    trigger = update_data.get("trigger") or auto.trigger or {}
    if body.trigger is not None or update_data.get("enabled") is True:
        await require_compatible_trigger(user.org_id, trigger, session)

    keep_alive = update_data.get("keep_alive", auto.keep_alive)
    if update_data.get("all_hands_mode") is True and "keep_alive" not in update_data:
        # Turning All Hands Mode on replaces a stored false. Only a false sent
        # in this same request is refused.
        keep_alive = None
    try:
        settled_keep_alive = all_hands_keep_alive(
            update_data.get("all_hands_mode", auto.all_hands_mode),
            continue_conversation_keep_alive(trigger, keep_alive),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if settled_keep_alive is not keep_alive:
        update_data["keep_alive"] = settled_keep_alive

    # The cap needs a fresh conversation. A continued conversation cannot apply
    # a new cap to later turns. Checked on the merged view, since a trigger
    # change alone can conflict with a stored cap. Null clears it and is always
    # accepted.
    if "max_budget_per_run" in update_data or body.trigger is not None:
        budget_conflict = max_budget_per_run_conflict(
            update_data.get("max_budget_per_run", auto.max_budget_per_run),
            trigger=trigger,
        )
        if budget_conflict:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, budget_conflict)

    disable_event: AutomationDisableEvent | None = None
    skip_pending_reason: str | None = None
    if update_data.get("enabled") is True:
        update_data["disabled_reason"] = None
        update_data["disabled_detail"] = None
        update_data["disabled_at"] = None
    elif update_data.get("enabled") is False:
        state = update_data.get("state")
        is_manual_inactive = state == ModelAutomationState.INACTIVE or (
            state is None and auto.state != ModelAutomationState.DRAFT
        )
        skip_pending_reason = (
            "Automation moved to draft by user"
            if state == ModelAutomationState.DRAFT
            else "Automation disabled by user"
        )
        if auto.enabled and is_manual_inactive:
            disabled_at = utcnow()
            disabled_detail = {"reason": "manual", "source": "user"}
            update_data["disabled_reason"] = "manual"
            update_data["disabled_detail"] = disabled_detail
            update_data["disabled_at"] = disabled_at
            disable_event = AutomationDisableEvent(
                automation_id=auto.id,
                reason="manual",
                detail=disabled_detail,
                source="manual",
            )

    if not plugin_update_requested and (
        "agent_profile_id" in update_data or "model" in update_data
    ):
        selected_profile = update_data.get("agent_profile_id", auto.agent_profile_id)
        validate_agent_profile_combination(selected_profile, body.model)
        if selected_profile != auto.agent_profile_id:
            # Only a newly selected profile is looked up: an update that sends
            # the current one back must not start failing because the profile
            # was deleted since, or the OpenHands API is down.
            await ensure_agent_profile_exists(
                selected_profile, request, user, runs_as_user_id=auto.user_id
            )
        if selected_profile:
            update_data["model"] = None
        elif "model" in update_data:
            # The model is a profile of the identity the automation runs as,
            # which an admin editing a teammate's automation does not share: a
            # resent profile is kept unchecked, like a resent agent profile, and
            # only the run-as identity's own clear falls back to its active one.
            if body.model is not None:
                if body.model != auto.model:
                    update_data["model"] = resolve_model_profile_for_user(
                        body.model, user
                    )
            elif auto.user_id == user.user_id:
                update_data["model"] = resolve_model_profile_for_user(None, user)

    # A preset automation bakes its prompt and repositories into the tarball the
    # dispatcher executes; the `prompt` column and preset metadata are a record
    # only. When either actually changes, rebuild the tarball once so the next
    # dispatch runs the edit instead of the original baked files. Prepared
    # before the locks below so storage I/O is never held under them and a
    # failure leaves the row untouched.
    original_prompt = auto.prompt
    staged_prompt = update_data.get("prompt", auto.prompt)
    prompt_changed = (
        "prompt" in update_data
        and isinstance(staged_prompt, str)
        and staged_prompt != original_prompt
    )
    new_repos = dump_repos(body.repos)
    repos_changed = repos_requested and new_repos != (
        (auto.preset_metadata or {}).get("repos") or []
    )
    files: dict[str, str | None] = {}
    if prompt_changed:
        files["prompt.txt"] = staged_prompt
    if repos_changed:
        files["repos_config.json"] = repos_config_json(new_repos) if new_repos else None
    staged_tarball_path: str | None = None
    staged_preset_metadata: dict[str, Any] | None = None
    if files:
        staged_tarball_path = await regenerate_preset_tarball(
            auto,
            files,
            session,
            background_tasks,
            source_path=update_data.get("tarball_path"),
            name=update_data.get("name"),
        )
        if staged_tarball_path is None and repos_changed:
            # Unlike the prompt column, recorded repositories that the tarball
            # does not clone would claim a checkout the next run never makes.
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "This automation's repositories cannot be changed: its preset "
                "tarball could not be rebuilt",
            )
        # Keep preset metadata in sync with the edit. Reassign the whole dict:
        # in-place mutation of a JSON column is not change-tracked.
        if auto.preset_metadata is not None:
            metadata = dict(auto.preset_metadata)
            if prompt_changed:
                metadata["prompt"] = staged_prompt
            if repos_changed:
                if new_repos:
                    metadata["repos"] = new_repos
                else:
                    metadata.pop("repos", None)
            staged_preset_metadata = metadata

    # Keep staged upload changes out of the database until admission is locked.
    with session.no_autoflush:
        if pool_changing and await lock_pool_change(
            session, user, auto, requested_pool_id
        ):
            update_data["concurrency_pool_id"] = requested_pool_id
        if factory_changing:
            await lock_factory_for_assignment(
                session, user.org_id, update_data["factory_id"]
            )

    for field, value in update_data.items():
        setattr(auto, field, value)
    if staged_tarball_path is not None:
        auto.tarball_path = staged_tarball_path
    if staged_preset_metadata is not None:
        auto.preset_metadata = staged_preset_metadata

    if skip_pending_reason is not None:
        await skip_pending_runs_for_disabled_automation(
            session,
            auto.id,
            reason=skip_pending_reason,
            disabled_detail=auto.disabled_detail,
            completed_at=auto.disabled_at,
        )
    if disable_event is not None:
        session.add(disable_event)

    # Note: updated_at is handled automatically by the model's onupdate=utcnow
    await session.flush()
    await session.refresh(auto)
    # A dirty definition wins over pending changes from Git. Local-only pool
    # assignments must not cause that overwrite, even alongside an activation.
    definition_fields = update_data.keys() - {"concurrency_pool_id"}
    if definition_fields or repos_requested:
        await mark_git_sync_dirty(
            session,
            auto,
            activation_only=not repos_requested
            and definition_fields
            <= {
                "enabled",
                "state",
                "disabled_reason",
                "disabled_detail",
                "disabled_at",
            },
        )
    updated_fields = sorted(
        update_data.keys() | ({"repos"} if repos_requested else set())
    )
    background_tasks.add_task(
        capture_automation_event,
        "automation_updated",
        request=request,
        user=user,
        automation=auto,
        properties={"updated_fields": updated_fields},
    )
    return AutomationResponse.model_validate(auto)


async def _soft_delete_automation(
    session: AsyncSession,
    auto: Automation,
    *,
    reason: str,
    detail_source: str,
    skip_reason: str,
) -> None:
    """Archive an automation: turn it off, record why, and skip its pending runs."""
    was_enabled = auto.enabled
    auto.enabled = False
    auto.state = ModelAutomationState.INACTIVE
    deleted_at = utcnow()
    auto.deleted_at = deleted_at
    if was_enabled:
        disabled_detail = {"reason": reason, "source": detail_source}
        auto.disabled_reason = reason
        auto.disabled_detail = disabled_detail
        auto.disabled_at = deleted_at
        session.add(
            AutomationDisableEvent(
                automation_id=auto.id,
                reason=reason,
                detail=disabled_detail,
                source=reason,
            )
        )
    await skip_pending_runs_for_disabled_automation(
        session,
        auto.id,
        reason=skip_reason,
        disabled_detail=auto.disabled_detail,
        completed_at=deleted_at,
        include_manual=True,
    )


@router.delete("/{automation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_automation(
    automation_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> None:
    """Soft delete an automation."""
    auto = await _get_org_automation(session, automation_id, user)
    await _assert_can_manage(auto, user)
    assert_direct_automation_edit_allowed(auto)
    await _soft_delete_automation(
        session,
        auto,
        reason="manual_delete",
        detail_source="user",
        skip_reason="Automation deleted by user",
    )
    await session.flush()
    await mark_git_sync_dirty(session, auto)
    await capture_automation_event(
        "automation_deleted",
        request=request,
        user=user,
        automation=auto,
    )


async def _pin_plugins_for_run_as_change(
    auto: Automation,
    session: AsyncSession,
    background_tasks: BackgroundTasks,
    secrets: PluginSecretLookup = no_plugin_secrets,
) -> None:
    """Pin the plugin refs of ``auto`` to commit SHAs for a service account.

    ``secrets`` are those of the new identity: a private source must be
    readable with its credentials.

    An automation runs the plugin code its ref points at. Under a service
    account that code would change, with no edit visible here, whenever anyone
    pushes to the plugin repo. Create and update pin the refs for a
    run-as-service-account automation; one that runs as a person may hold
    branch refs, so the run-as change pins them the same way:

    - plugin spec: the manifest is resolved as on create, and the resolved SHAs
      of the plugin and its secondary plugins replace the stored refs. The
      stored ``entrypoint`` and ``setup_script_path`` are taken from that
      manifest, so they match the pinned commit if the branch moved since
      create. The agent profile is not checked here: each run re-reads the
      manifest at the pin and validates the profile against it.
    - plugin preset: each ref in ``preset_metadata`` is resolved, and the
      tarball's ``plugins_config.json`` is rewritten with the SHAs.

    Raises:
        HTTPException: 422 when a plugin cannot be fetched or validated, or
            when its refs cannot be checked (experiment variants keep their
            plugins only inside the tarball).
    """
    if auto.plugin_spec:
        plugin = AutomationPluginSource.model_validate(auto.plugin_spec.get("plugin"))
        (
            config,
            manifest,
            resolved_ref,
            required_plugins,
        ) = await _fetch_validated_plugin_manifest(
            plugin, auto.plugin_spec.get("config"), secrets
        )
        runtime_fields = _plugin_runtime_fields(
            plugin=plugin,
            plugin_config=config,
            manifest=manifest,
            model=None,
            agent_profile_id=None,
            pinned_ref=resolved_ref,
            pinned_required_plugins=required_plugins,
        )
        auto.plugin_spec = runtime_fields["plugin_spec"]
        auto.outcome_stream_name = runtime_fields["outcome_stream_name"]
        auto.entrypoint = runtime_fields["entrypoint"]
        auto.setup_script_path = runtime_fields["setup_script_path"]
    elif (auto.preset_metadata or {}).get("preset_type") == "plugin":
        plugins = (auto.preset_metadata or {}).get("plugins")
        if plugins is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Plugin refs cannot be checked for this automation, so it "
                "cannot run as a service account",
            )
        try:
            pinned = await pin_plugin_refs(
                plugins,
                allow_local_sources=_allow_local_plugin_sources(),
                secrets=secrets,
            )
        except PluginSpecError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc
        if pinned == plugins:
            return
        new_tarball_path = await regenerate_preset_tarball(
            auto,
            {"plugins_config.json": json.dumps(pinned, indent=2)},
            session,
            background_tasks,
        )
        if new_tarball_path is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The plugin refs of this automation cannot be pinned, so it "
                "cannot run as a service account",
            )
        auto.tarball_path = new_tarball_path
        auto.preset_metadata = {**(auto.preset_metadata or {}), "plugins": pinned}


@router.post("/{automation_id}/run-as")
async def change_run_as(
    automation_id: uuid.UUID,
    body: ChangeRunAsRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationResponse:
    """Make an automation run as a service account of the org, or as the caller.

    Only holders of ``manage_automations`` may change it: to a service account
    (``to: service``) or to themselves (``to: self``). The automation keeps its
    id, KV store and creator, but ends INACTIVE: a person must re-enable it
    under the new identity. Refused (409) while a run is PENDING or RUNNING,
    when the automation is a draft, or when its internal upload is used by
    another automation.

    Conversation ids of subject-keyed runs include the service account for an
    automation that runs as one (``subjects.conversation_id_for``): after a
    change to a service account, new events start new conversations, and a
    change back to a user restores the old ids.

    Plugin refs are pinned to commit SHAs on a change to a service account
    (see ``_pin_plugins_for_run_as_change``).

    Known limits:

    - ``keep_alive`` and deferred-cleanup sandboxes of runs that already
      finished are cleaned up with the NEW identity's key after the change.
      They can outlive the change until the runtime TTL.
    - The live-run check and the commit are not under a row lock. A run
      dispatched in between can finish under the old identity's key and get
      403 on its callbacks, until the watchdog times it out.
    """
    auto = await _get_org_automation(session, automation_id, user)
    # As on create (``resolve_run_as``): a service account must not make an
    # automation run as itself, whatever its permissions.
    refuse_service_account(
        user, "A service account cannot change who an automation runs as"
    )
    require_run_as_permission(
        user, "Only admins and owners can change who an automation runs as"
    )
    # Pinning plugin refs flushes before the identity changes; label the whole
    # request so its audit row reads as one run-as change.
    set_audit_actor(session, AuditActor.from_user(user), action="run_as_change")
    if body.to == "self":
        new_run_as = ResolvedRunAs(user.user_id, AutomationRunAsKind.USER)
    else:
        assert body.service_account_id is not None  # guaranteed by the schema
        new_run_as = ResolvedRunAs(body.service_account_id, AutomationRunAsKind.SERVICE)

    if (auto.user_id, auto.run_as_kind) == (new_run_as.user_id, new_run_as.kind):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="The automation already runs as this identity",
        )
    if auto.state == ModelAutomationState.DRAFT:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="A draft automation cannot change who it runs as",
        )
    live_run = await session.scalar(
        select(AutomationRun.id)
        .where(
            AutomationRun.automation_id == auto.id,
            AutomationRun.status.in_(
                (AutomationRunStatus.PENDING, AutomationRunStatus.RUNNING)
            ),
        )
        .limit(1)
    )
    if live_run is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="The automation has a pending or running run; wait for it to "
            "finish or cancel it",
        )

    if new_run_as.kind == AutomationRunAsKind.SERVICE:
        await verify_service_account(
            new_run_as.user_id,
            user.org_id,
            get_http_client(request),
            field="service_account_id",
        )
        await _pin_plugins_for_run_as_change(
            auto,
            session,
            background_tasks,
            _plugin_secrets_for(request, new_run_as.user_id, user.org_id),
        )
    # After pinning (which may replace the tarball) and before the identity
    # changes, so a 409 for a shared upload leaves the row as it was.
    await assign_upload_to_run_as(
        session, auto.tarball_path, user.org_id, new_run_as, automation_id=auto.id
    )

    now = utcnow()
    disabled_detail = {"reason": "run_as_changed", "source": "run_as_change"}
    auto.user_id = new_run_as.user_id
    auto.run_as_kind = new_run_as.kind
    if new_run_as.kind == AutomationRunAsKind.SERVICE:
        # A service account's automations are visible to the organization.
        auto.visibility = AutomationVisibility.ORGANIZATION
    else:
        # Only a service account's automation can have All Hands Mode on.
        auto.all_hands_mode = False
    auto.enabled = False
    auto.state = ModelAutomationState.INACTIVE
    auto.disabled_reason = "run_as_changed"
    auto.disabled_detail = disabled_detail
    auto.disabled_at = now
    session.add(
        AutomationDisableEvent(
            automation_id=auto.id,
            reason="run_as_changed",
            detail=disabled_detail,
            source="run_as_change",
        )
    )
    # No run is live (409 above); this covers one accepted since that check.
    await skip_pending_runs_for_disabled_automation(
        session,
        auto.id,
        reason="Automation now runs as a new identity",
        disabled_detail=disabled_detail,
        completed_at=now,
        include_manual=True,
    )
    # Conversations started under the old identity must not be continued as the
    # new one: stop routing events to them. The run rows keep their subject keys.
    await session.execute(
        update(AutomationRun)
        .where(
            AutomationRun.automation_id == auto.id,
            AutomationRun.subject_key.isnot(None),
            AutomationRun.subject_released_at.is_(None),
        )
        .values(subject_released_at=now)
    )
    await session.flush()
    await session.refresh(auto)
    await mark_git_sync_dirty(session, auto)
    await capture_automation_event(
        "automation_run_as_changed",
        request=request,
        user=user,
        automation=auto,
        properties={"to": body.to},
    )
    return AutomationResponse.model_validate(auto)


@router.get("/{automation_id}/tarball")
async def download_automation_tarball(
    automation_id: uuid.UUID,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
    file_store: FileStore = Depends(get_file_store),
) -> Response:
    """Download the tarball for an automation.

    - Internal uploads (oh-internal://): returns the raw tarball bytes as an
      attachment.
    - https:// URLs: returns a 302 redirect to the external URL.
    - s3:// or gs:// URLs: returns 422 (cannot proxy cloud storage URLs).
    - 404 if the automation has no accessible tarball.
    """
    auto = await _get_org_automation(session, automation_id, user)

    upload_id = parse_internal_upload_id(auto.tarball_path)
    if upload_id is not None:
        upload = await get_org_upload(session, upload_id, auto.org_id)
        if upload is None or upload.deleted_at is not None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Tarball not found (underlying upload may have been deleted)",
            )
        try:
            data = await asyncio.to_thread(file_store.read, upload.storage_path)
        except FileNotFoundError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Tarball file not found in storage",
            )
        except Exception as e:
            logger.error("Failed to read tarball from storage: %s", e)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to retrieve tarball from storage",
            )
        unsafe_chars = r'[\x00-\x1f\x7f"\\\/]'
        safe_name = re.sub(unsafe_chars, "", auto.name) or "automation"
        if safe_name.isascii():
            disposition = f'attachment; filename="{safe_name}.tar"'
        else:
            # NFKD keeps accented letters' base form ("Café" -> "Cafe"), but it
            # also maps compatibility characters onto removed ones (U+FF02 ->
            # '"'), so sanitize again before dropping what is still non-ASCII.
            normalized = re.sub(
                unsafe_chars, "", unicodedata.normalize("NFKD", safe_name)
            )
            ascii_name = normalized.encode("ascii", errors="ignore").decode()
            fallback = " ".join(ascii_name.split()) or "automation"
            disposition = (
                f'attachment; filename="{fallback}.tar"; '
                f"filename*=UTF-8''{quote(safe_name + '.tar', safe='')}"
            )
        return Response(
            content=data,
            media_type="application/x-tar",
            headers={"Content-Disposition": disposition},
        )

    if is_http_url(auto.tarball_path):
        return RedirectResponse(url=auto.tarball_path, status_code=302)

    scheme = (
        auto.tarball_path.split("://")[0] if "://" in auto.tarball_path else "unknown"
    )
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=(
            f"Cannot proxy {scheme}:// tarball URLs. "
            "Retrieve the tarball_path from GET /api/automation/v1/{automation_id} "
            "and access the file directly."
        ),
    )


# --- Runs ---


@router.post("/{automation_id}/dispatch", status_code=status.HTTP_201_CREATED)
async def dispatch_automation(
    automation_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationRunResponse:
    """Manually dispatch an automation run.

    Creates a PENDING run for the specified automation, which will be
    picked up by the dispatcher and executed.
    """
    auto = await _get_org_automation(session, automation_id, user)
    await _assert_can_manage(auto, user)
    await _assert_normal_api_can_use_draft_artifact(session, auto)

    telemetry_context = get_request_telemetry_context(request)
    with span(
        "automation.manual_dispatch.receive",
        automation_attributes(
            auto,
            None,
            **{"automation.run.trigger_source": "manual"},
        ),
    ):
        run = await create_pending_run(
            session,
            auto,
            telemetry_distinct_id=telemetry_context.frontend_distinct_id,
            trigger_source="manual",
            triggered_by_user_id=user.user_id,
            observability_parent_span_context=current_span_context(),
        )
        run_created_attributes = automation_attributes(auto, run)
        with span("automation.route.run_created", run_created_attributes):
            add_event("automation.route.run_created", run_created_attributes)
    await session.flush()
    await session.refresh(run)
    await capture_automation_event(
        "automation_run_created",
        request=request,
        user=user,
        automation=auto,
        run=run,
        properties={"trigger_source": "manual"},
    )
    return (await run_responses(session, user, auto, [run]))[0]


@router.get("/{automation_id}/runs")
async def list_automation_runs(
    automation_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationRunListResponse:
    """List runs for a specific automation.

    Returns runs ordered by creation time (latest first), with pagination.
    """
    # Verify the automation exists and belongs to the caller's org
    auto = await _get_org_automation(session, automation_id, user)

    # Count lifetime runs by status for this automation
    count_result = await session.execute(
        select(AutomationRun.status, func.count())
        .where(AutomationRun.automation_id == automation_id)
        .group_by(AutomationRun.status)
    )
    status_counts = {run_status.value: count for run_status, count in count_result}
    total = sum(status_counts.values())

    # Fetch paginated runs ordered by latest first
    result = await session.execute(
        select(AutomationRun)
        .where(AutomationRun.automation_id == automation_id)
        # id breaks exact created_at ties, so offset pages stay stable.
        .order_by(AutomationRun.created_at.desc(), AutomationRun.id.desc())
        .offset(offset)
        .limit(limit)
    )
    runs = result.scalars().all()

    return AutomationRunListResponse(
        runs=await run_responses(session, user, auto, runs),
        total=total,
        status_counts=status_counts,
    )


@router.get("/{automation_id}/changes")
async def list_automation_changes(
    automation_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationChangeListResponse:
    """List who changed an automation and which fields, latest first.

    Field names only, never values. A soft-deleted automation is a 404, so its
    history is not readable through the API.

    ``created_at`` is written from Python with microseconds, so changes made in
    the same second still list newest first on SQLite. Rows written before that
    (whole seconds on SQLite) can tie; ``id`` keeps their order stable.
    """
    await _get_org_automation(session, automation_id, user)

    total = await session.scalar(
        select(func.count())
        .select_from(AutomationChangeEvent)
        .where(
            AutomationChangeEvent.org_id == user.org_id,
            AutomationChangeEvent.automation_id == automation_id,
        )
    )
    result = await session.execute(
        select(AutomationChangeEvent)
        .where(
            AutomationChangeEvent.org_id == user.org_id,
            AutomationChangeEvent.automation_id == automation_id,
        )
        # id only breaks exact ties (rows from before created_at had a Python
        # default), so offset pages keep one order across requests.
        .order_by(
            AutomationChangeEvent.created_at.desc(), AutomationChangeEvent.id.desc()
        )
        .offset(offset)
        .limit(limit)
    )
    return AutomationChangeListResponse(
        changes=[AutomationChangeResponse.model_validate(e) for e in result.scalars()],
        total=total or 0,
    )


# --- Run completion callback ---


@router.post("/runs/{run_id}/complete")
async def complete_run(
    run_id: uuid.UUID,
    body: RunCompleteRequest,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationRunResponse:
    """Receive completion callback from the SDK running inside a sandbox.

    Called by ``OpenHandsCloudWorkspace.__exit__`` when the automation
    entry-point finishes (success or failure).  Transitions the run from
    RUNNING → COMPLETED or RUNNING → FAILED.

    Authenticated via the same credentials that were passed into
    the sandbox.  The credentials are validated against ``/api/v1/users/me``
    (by ``authenticate_request``) and the resulting user must own the run's
    parent automation.

    If keep_alive is not true, the sandbox is torn down once
    ``sandbox_event_flush_grace_seconds`` have passed, so the agent server can
    post the conversation's last buffered events to the app server first. It
    is deleted by the watchdog when ``sandbox_cleanup_due_at`` passes; with
    ``sandbox_cleanup_delay_seconds`` set it is paused after the grace period
    and deleted once the delay has passed. With both at 0 it is deleted at
    once. keep_alive=true leaves cleanup to the runtime TTL reaper.
    """
    result = await session.execute(
        select(AutomationRun)
        .where(AutomationRun.id == run_id)
        .options(selectinload(AutomationRun.automation))
    )
    run = result.scalars().first()
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Run not found")

    # Verify the caller owns this automation
    automation = run.automation
    if automation.user_id != user.user_id or automation.org_id != user.org_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Not your automation")

    # Optimistic locking: only update if the run is still RUNNING.
    # This prevents races between the watchdog and the callback.
    now = utcnow()
    from openhands.automation.config import get_settings

    settings = get_settings()
    cleanup_delay = settings.sandbox_cleanup_delay_seconds
    flush_grace = settings.sandbox_event_flush_grace_seconds
    # A sandbox shared with other conversations is never torn down for a run.
    tear_down = (
        bool(run.sandbox_id)
        and automation.keep_alive is not True
        and run.sandbox_shared is not True
    )
    defer_cleanup = tear_down and (cleanup_delay > 0 or flush_grace > 0)
    new_status = (
        AutomationRunStatus.COMPLETED
        if body.status == "COMPLETED"
        else AutomationRunStatus.FAILED
    )
    values: dict = {
        "status": new_status,
        "completed_at": now,
    }
    if defer_cleanup:
        values["sandbox_cleanup_due_at"] = now + timedelta(
            seconds=max(cleanup_delay, flush_grace)
        )
    if body.conversation_id:
        values["conversation_id"] = body.conversation_id
    if body.cost is not None:
        values["cost"] = body.cost
    if body.status == "FAILED":
        error_detail = (
            format_callback_error(body.error)
            if body.error
            else "Completion callback reported failure"
        )
        values["error_detail"] = error_detail
        values["status_detail"] = run_status_detail_from_callback_error(
            body.error or error_detail,
            formatted_detail=error_detail,
            previous=run.status_detail,
        )
    elif body.status == "COMPLETED":
        # Task outcomes and blocking factors are agent/user-level result metadata;
        # only SDK callback errors and system dispatch errors feed auto-disablement.
        values["status_detail"] = None
    if body.conversation_id:
        finish_tool_response = await fetch_latest_finish_tool_response_for_run(
            run, body.conversation_id
        )
        if finish_tool_response is not None:
            values["run_metadata"] = {
                **(run.run_metadata or {}),
                "finish_tool_response": finish_tool_response,
            }

    stmt = (
        update(AutomationRun)
        .where(
            AutomationRun.id == run_id,
            AutomationRun.status == AutomationRunStatus.RUNNING,
        )
        .values(**values)
    )
    db_result: CursorResult = await session.execute(stmt)  # type: ignore[assignment]

    reconciled = False
    if db_result.rowcount == 0:
        # See the *current* terminal state, not the pre-UPDATE snapshot
        # (the watchdog may have committed FAILED while we held a stale row).
        await session.refresh(run)
        if (
            new_status == AutomationRunStatus.COMPLETED
            and run.status == AutomationRunStatus.FAILED
            and (run.error_detail or "").startswith("Timed out: ")
        ):
            # The watchdog guessed FAILED at its deadline; the callback is
            # direct proof the entrypoint finished successfully. Flip it.
            # The "Timed out: " prefix is written only by the watchdog, so
            # dispatcher-authored failures and cancellations still 409.
            values["error_detail"] = None
            reconcile_stmt = (
                update(AutomationRun)
                .where(
                    AutomationRun.id == run_id,
                    AutomationRun.status == AutomationRunStatus.FAILED,
                    AutomationRun.error_detail.startswith("Timed out: "),
                )
                .values(**values)
            )
            reconcile_result: CursorResult = await session.execute(  # type: ignore[assignment]
                reconcile_stmt
            )
            reconciled = reconcile_result.rowcount > 0
        if not reconciled:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"Run is {run.status.value}, expected RUNNING",
            )
    if new_status == AutomationRunStatus.FAILED:
        automation_disabled = await maybe_disable_unhealthy_automation(
            session,
            automation.id,
        )
    else:
        automation_disabled = False

    await session.refresh(run)
    logger.info("Run %s → %s", run_id, new_status.value)
    callback_attributes = automation_attributes(
        automation,
        run,
        **{
            "automation.conversation_id": body.conversation_id,
            "openhands.conversation_id": body.conversation_id,
            "automation.callback.reconciled_watchdog_timeout": reconciled,
        },
    )
    with span(
        "automation.callback.received",
        callback_attributes,
        parent_span_context=request.headers.get(
            "X-OpenHands-Observability-Parent-Span-Context"
        ),
    ):
        add_event(
            "automation.run.completed"
            if new_status == AutomationRunStatus.COMPLETED
            else "automation.run.failed",
            callback_attributes,
        )
    telemetry_properties: dict = {"trigger_source": "callback"}
    if reconciled:
        telemetry_properties["reconciled_watchdog_timeout"] = True
    if automation_disabled:
        telemetry_properties["automation_disabled"] = True

    await capture_automation_event(
        "automation_run_completed"
        if new_status == AutomationRunStatus.COMPLETED
        else "automation_run_failed",
        request=request,
        user=user,
        automation=automation,
        run=run,
        properties=telemetry_properties,
    )
    await record_first_run_outcome(run, new_status, "execution", session=session)

    # A `continue_conversation` automation is forced keep_alive at creation, so
    # deleting the sandbox out from under its conversation is already excluded
    # here without a second condition. A deferred deletion is left to the
    # watchdog; only a pause, or a deletion with no grace, happens from here.
    if tear_down and run.sandbox_id and (cleanup_delay > 0 or flush_grace == 0):
        api_key = user.api_key
        if api_key is None:
            # Cookie-authenticated users don't carry an API key;
            # mint a temporary per-user key for sandbox cleanup.
            try:
                api_key = await get_api_key_for_automation_run(run)
            except (APIKeyError, ValueError):
                logger.warning(
                    "Could not mint API key for sandbox cleanup (run %s), "
                    "skipping cleanup",
                    run_id,
                )
                api_key = None

        if api_key is not None:
            if cleanup_delay > 0:
                # Pause so the conversation stays resumable; the watchdog
                # deletes the sandbox at sandbox_cleanup_due_at. A lost pause
                # only leaves the sandbox running until then.
                _spawn_teardown(
                    _pause_after_event_flush(
                        flush_grace,
                        api_url=settings.openhands_api_base_url,
                        api_key=api_key,
                        sandbox_id=run.sandbox_id,
                        run_id=str(run_id),
                    )
                )
            else:
                _spawn_teardown(
                    cleanup_sandbox(
                        api_url=settings.openhands_api_base_url,
                        api_key=api_key,
                        sandbox_id=run.sandbox_id,
                        run_id=str(run_id),
                    )
                )

    return AutomationRunResponse.model_validate(run)


_pending_teardowns: set[asyncio.Task] = set()


def _spawn_teardown(coro: Coroutine[Any, Any, Any]) -> None:
    # Hold a reference: the event loop keeps only weak ones to its tasks.
    task = asyncio.create_task(coro)
    _pending_teardowns.add(task)
    task.add_done_callback(_pending_teardowns.discard)


async def _pause_after_event_flush(grace_seconds: int, **pause_kwargs: str) -> None:
    """Pause the sandbox once its agent server has flushed buffered events."""
    await asyncio.sleep(grace_seconds)
    await pause_sandbox(**pause_kwargs)


# --- Run phase reporting ---


@router.post("/runs/{run_id}/phase")
async def report_run_phase(
    run_id: uuid.UUID,
    body: RunPhaseRequest,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationRunResponse:
    """Record a live progress phase reported from inside the sandbox.

    Best-effort telemetry for the dashboard: authenticated with the same
    credentials injected into the sandbox (see ``complete_run``), the caller
    must own the run's parent automation, and the write only lands while the
    run is still PENDING or RUNNING (409 once terminal).
    """
    result = await session.execute(
        select(AutomationRun)
        .where(AutomationRun.id == run_id)
        .options(selectinload(AutomationRun.automation))
    )
    run = result.scalars().first()
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Run not found")

    # Verify the caller owns this automation
    automation = run.automation
    if automation.user_id != user.user_id or automation.org_id != user.org_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Not your automation")

    stmt = (
        update(AutomationRun)
        .where(
            AutomationRun.id == run_id,
            AutomationRun.status.in_(
                (AutomationRunStatus.PENDING, AutomationRunStatus.RUNNING)
            ),
        )
        .values(current_phase=body.phase)
    )
    db_result: CursorResult = await session.execute(stmt)  # type: ignore[assignment]
    if db_result.rowcount == 0:
        await session.refresh(run)
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Run is {run.status.value}, expected PENDING or RUNNING",
        )

    await session.refresh(run)
    return AutomationRunResponse.model_validate(run)


# --- Run cancellation ---


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> AutomationRunResponse:
    """Cancel a pending or running automation run.

    For PENDING runs, prevents future dispatch.
    For RUNNING runs, marks as cancelled and stops the run's work: Cloud runs
    lose their sandbox; local runs share one persistent agent server, so only
    the run's entrypoint command is stopped. A Cloud run in a sandbox shared
    with other conversations is stopped the same way, and its conversation
    paused.
    Returns 409 if the run is already in a terminal state.
    """
    result = await session.execute(
        select(AutomationRun)
        .where(AutomationRun.id == run_id)
        .options(selectinload(AutomationRun.automation))
    )
    run = result.scalars().first()
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Run not found")

    automation = run.automation
    if automation.org_id != user.org_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Not your automation")
    await _assert_can_manage(automation, user)

    # Only PENDING and RUNNING runs can be cancelled
    if run.status not in (AutomationRunStatus.PENDING, AutomationRunStatus.RUNNING):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=(
                f"Run is {run.status.value}, only PENDING or"
                " RUNNING runs can be cancelled"
            ),
        )

    now = utcnow()
    stmt = (
        update(AutomationRun)
        .where(
            AutomationRun.id == run_id,
            AutomationRun.status.in_(
                [AutomationRunStatus.PENDING, AutomationRunStatus.RUNNING]
            ),
        )
        .values(
            status=AutomationRunStatus.CANCELLED,
            completed_at=now,
            error_detail="Cancelled by user",
            status_detail=None,
            # A cancelled run never opens or continues its conversation, so it
            # gives up its subject in this same update, sandbox or not. Left
            # held, a run cancelled before it started would keep absorbing the
            # subject's later events as turns it will never read.
            subject_released_at=case(
                (AutomationRun.subject_key.is_not(None), now),
                else_=AutomationRun.subject_released_at,
            ),
        )
    )
    db_result: CursorResult = await session.execute(stmt)  # type: ignore[assignment]

    if db_result.rowcount == 0:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Run state changed concurrently, cancellation failed",
        )

    await session.refresh(run)
    logger.info("Run %s cancelled by user", run_id)
    await capture_automation_event(
        "automation_run_cancelled",
        request=request,
        user=user,
        automation=automation,
        run=run,
        properties={"trigger_source": "manual"},
    )

    # Clean up sandbox for runs that were RUNNING. Cancelling is explicit, so
    # unlike `complete_run` the sandbox goes even when the run owns a subject;
    # the update above already released it. The key stays on the row as the
    # record of what this run was about. A sandbox shared with other
    # conversations stays; only the run's own work is stopped in it.
    if run.sandbox_id and run.sandbox_shared is not True:
        from openhands.automation.config import get_settings

        settings = get_settings()
        api_key = user.api_key
        if api_key is None:
            try:
                api_key = await get_api_key_for_automation_run(run)
            except (APIKeyError, ValueError):
                logger.warning(
                    "Could not mint API key for sandbox cleanup (run %s), "
                    "skipping cleanup",
                    run_id,
                )
                api_key = None

        if api_key is not None:
            asyncio.create_task(
                cleanup_sandbox(
                    api_url=settings.openhands_api_base_url,
                    api_key=api_key,
                    sandbox_id=run.sandbox_id,
                    run_id=str(run_id),
                )
            )
    elif run.bash_command_id:
        await get_backend(run).stop_command(run.bash_command_id)

    return AutomationRunResponse.model_validate(run)


# --- Helpers ---


async def _get_org_automation(
    session: AsyncSession,
    automation_id: uuid.UUID,
    user: AuthenticatedUser,
) -> Automation:
    """Fetch a non-deleted automation in the caller's org that the caller may see.

    Another member's private automation is a 404, like one in another org.
    """
    result = await session.execute(
        select(Automation).where(
            Automation.id == automation_id,
            visible_to(user),
            Automation.deleted_at.is_(None),
        )
    )
    auto = result.scalars().first()
    if auto is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Automation not found",
        )
    return auto
