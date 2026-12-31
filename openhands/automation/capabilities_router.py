"""Capability discovery and preflight validation for automation setup UIs.

A setup UI needs two answers before it creates anything: what this deployment
supports, so it never offers an option that cannot work, and whether a draft is
acceptable, so a bad configuration is caught before an automation exists.
Neither endpoint writes.
"""

import logging
import uuid
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.automation.auth import AuthenticatedUser, require_permission
from openhands.automation.concurrency import authorize_pool_change
from openhands.automation.config import get_config
from openhands.automation.db import get_session
from openhands.automation.draft_schemas import (
    FINAL_DRAFT_MODELS,
    normalize_draft_body,
)
from openhands.automation.event_schemas import parse_event
from openhands.automation.event_schemas.catalog import (
    SOURCE_LABELS,
    event_options,
    pattern_can_match,
    supported_event_patterns,
)
from openhands.automation.factory.router import authorize_factory_change
from openhands.automation.filter_eval import FilterFunctions
from openhands.automation.providers import builtin_sources
from openhands.automation.scheduler import POLL_INTERVAL_SECONDS
from openhands.automation.schemas import (
    CapabilitiesResponse,
    CronCapabilities,
    CronTrigger,
    DraftValidationError,
    EventCapabilities,
    EventOption,
    EventTrigger,
    TriggerCapabilities,
    ValidateDraftRequest,
    ValidateDraftResponse,
)
from openhands.automation.trigger_matcher import matches_trigger
from openhands.automation.utils.cron import min_interval_seconds
from openhands.automation.utils.event_sources import (
    configured_stream_sources,
    custom_event_sources,
    get_event_source_delivery,
)
from openhands.automation.utils.model_profiles import (
    ensure_agent_profile_exists,
    validate_agent_profile_combination,
    validate_model_profile_for_user,
)
from openhands.automation.utils.timeout import get_max_automation_timeout_seconds
from openhands.automation.webhook_policy import trigger_webhook_validation_errors
from openhands.workspace import GitProvider


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Capabilities"])

_require_view_automations = require_permission("view_automations")

# Features every deployment has: they come from the SDK code the service
# packages into a run, not from configuration.
_FACTORY_METRIC_CARD_READS_FEATURE = "factoryMetricCardReads"

_STATIC_FEATURES = (
    # An automation that runs as a service account can let every member of the
    # organization follow up on its conversations (All Hands Mode).
    "allHandsMode",
    "automationDescription",
    "automationDrafts",
    # An automation that runs as a person can be private, and its visibility
    # is reported.
    "automationVisibility",
    # Automations can share named concurrency pools with their own run limits.
    "concurrencyPools",
    "conversationDispatch",
    # Can run a client-supplied tarball, so an entry may ship a script bundle.
    "customTarball",
    # Factories can be created, and automations created in or moved into one.
    "factories",
    # A card placed on a factory page can be saved with its own title and footer.
    "factoryPageCardDisplay",
    # A placement on a factory page keeps its own saved options.
    "factoryPageCardOptions",
    # A page can place Canvas sample cards (`sample:` ids) and keep their options.
    "factoryPageSampleCards",
    "mcpTools",
    "presetPlugin",
    "presetPrompt",
    "repoClone",
    # A preset's repositories can be changed with PATCH after creation.
    "repoUpdate",
    "pluginConfigUpdate",
    # An automation can run as a service account, and its run-as kind is
    # reported; admins may edit and enable those.
    "serviceAccountRunAs",
)

# Tags Pydantic inserts into an error location for the trigger union.
_TRIGGER_TAGS = frozenset({"cron", "event"})


@router.get("/capabilities", response_model_exclude_none=True)
async def get_capabilities(
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> CapabilitiesResponse:
    """Describe what this deployment supports, before anything is configured.

    Custom webhook sources are organization-scoped, so this response describes
    what the calling organization can do here.
    """
    config = get_config()

    # In cloud mode every run needs a minted API key, which needs the service
    # key. Without it the service accepts work it cannot execute, so it offers
    # nothing rather than letting a setup form proceed into certain failure.
    if not (config.service.is_local_mode or config.service.service_key):
        return CapabilitiesResponse(
            ready=False,
            max_automation_timeout_seconds=get_max_automation_timeout_seconds(),
            trigger_kinds=[],
            event_sources=[],
            event_types=[],
            event_types_by_source={},
            triggers=TriggerCapabilities(),
            features=[],
            repo_providers=[],
        )

    webhook_sources = {
        *(builtin_sources() if config.service.webhook_secret else []),
        *await custom_event_sources(user.org_id, session),
    }
    event_sources = sorted({*webhook_sources, *configured_stream_sources(user.org_id)})

    # Not a packaged-code feature: the id is passed through to the run, whose
    # conversation server resolves it - the Agent Server locally, the OpenHands
    # app server in cloud, which has to be a version that serves
    # /api/agent-profiles.
    features = [
        *_STATIC_FEATURES,
        "agentProfiles",
        "pluginSpecAgentProfiles",
        "presetAgentProfiles",
    ]
    if webhook_sources:
        features.append("webhookDelivery")
    if config.kv.enabled:
        features.extend(["kvStore", "outcomes"])
    if config.service.expensive_reads_enabled:
        features.append(_FACTORY_METRIC_CARD_READS_FEATURE)
    # Runs with max_budget_per_run fail closed unless their agent server
    # advertises the conversation budget contract. Prompt presets pass it to
    # the conversation they start; custom SDK code receives it in the run env.
    features.append("maxBudgetPerRun")

    return CapabilitiesResponse(
        ready=True,
        max_automation_timeout_seconds=get_max_automation_timeout_seconds(),
        trigger_kinds=["cron", "event"] if event_sources else ["cron"],
        event_sources=event_sources,
        event_types=(
            supported_event_patterns("github") or []
            if "github" in event_sources
            else []
        ),
        event_types_by_source={
            source: patterns
            for source in event_sources
            if (patterns := supported_event_patterns(source)) is not None
        },
        event_options_by_source={
            source: [EventOption.model_validate(option) for option in options]
            for source in event_sources
            if (options := event_options(source)) is not None
        },
        triggers=TriggerCapabilities(
            cron=CronCapabilities(
                min_interval_seconds=_cron_interval_floor(),
                timezones=sorted(available_timezones()),
            ),
            event=(
                EventCapabilities(
                    filter_functions=sorted(FilterFunctions.FUNCTION_TABLE)
                )
                if event_sources
                else None
            ),
        ),
        features=sorted(features),
        # The SDK packaged into a run decides which providers' tokens it can
        # clone with, so a setup form can offer exactly those repositories.
        repo_providers=sorted(provider.value for provider in GitProvider),
    )


@router.post("/validate")
async def validate_draft(
    body: ValidateDraftRequest,
    request: Request,
    user: AuthenticatedUser = Depends(_require_view_automations),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> ValidateDraftResponse:
    """Validate a draft automation without creating it.

    An invalid draft is still a successful validation: the response is 200 with
    `valid` false and one error per problem, each addressed to the field that
    caused it. Only a malformed request envelope is a 4xx.
    """
    logger.info(
        "Validating draft for %s (automation_id=%s)", body.endpoint, body.automation_id
    )

    try:
        normalized_draft = normalize_draft_body(body.endpoint, body.draft)
        draft = FINAL_DRAFT_MODELS[body.endpoint].model_validate(normalized_draft)
    except ValidationError as e:
        return ValidateDraftResponse(valid=False, errors=_schema_errors(e))

    # Asked first, before this request touches the database, and reported last.
    # A failure to ask must not cost the caller the verdicts below: preflight is
    # advisory and creation repeats the check, so the profile is left unjudged.
    profile_error: DraftValidationError | None = None
    try:
        await ensure_agent_profile_exists(
            draft.agent_profile_id,
            request,
            user,
            runs_as_user_id=draft.run_as_user_id,
        )
    except HTTPException as e:
        if e.status_code == 422:
            profile_error = _agent_profile_error(e)
        else:
            logger.warning("Preflight could not check the agent profile: %s", e)

    errors: list[DraftValidationError] = []
    sample_event_matched: bool | None = None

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

    try:
        validate_agent_profile_combination(draft.agent_profile_id, draft.model)
    except HTTPException as e:
        errors.append(_agent_profile_error(e))

    errors.extend(await factory_id_errors(draft.factory_id, user, session))
    errors.extend(
        await concurrency_pool_id_errors(draft.concurrency_pool_id, user, session)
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
            if body.sample_event is not None:
                try:
                    event = parse_event(
                        trigger.source,
                        body.sample_event,
                        event_key_expr=delivery.event_key_expr,
                    )
                except ValueError as e:
                    errors.append(
                        DraftValidationError(
                            field="sampleEvent",
                            code="unparseable_sample_event",
                            message=str(e),
                        )
                    )
                else:
                    sample_event_matched = matches_trigger(
                        trigger, trigger.source, event.event_key, body.sample_event
                    )

    if profile_error is not None:
        errors.append(profile_error)

    return ValidateDraftResponse(
        valid=not errors,
        errors=errors,
        sample_event_matched=sample_event_matched,
    )


async def factory_id_errors(
    factory_id: uuid.UUID | None, user: AuthenticatedUser, session: AsyncSession
) -> list[DraftValidationError]:
    """The problems creating the draft in ``factory_id`` would hit: the same
    checks the create endpoints make, reported before the real create fails."""
    if factory_id is None:
        return []
    try:
        await authorize_factory_change(session, user, factory_id)
    except HTTPException as e:
        return [
            DraftValidationError(
                field="factory_id",
                code=f"factory_id_{e.status_code}",
                message=str(e.detail),
            )
        ]
    return []


async def concurrency_pool_id_errors(
    pool_id: uuid.UUID | None, user: AuthenticatedUser, session: AsyncSession
) -> list[DraftValidationError]:
    """The problems creating the draft in ``pool_id`` would hit: permission
    to manage pools and the pool's existence in the caller's organization."""
    if pool_id is None:
        return []
    try:
        await authorize_pool_change(session, user, pool_id)
    except HTTPException as e:
        return [
            DraftValidationError(
                field="concurrency_pool_id",
                code=f"concurrency_pool_id_{e.status_code}",
                message=str(e.detail),
            )
        ]
    return []


def _agent_profile_error(error: HTTPException) -> DraftValidationError:
    return DraftValidationError(
        field="agent_profile_id",
        code="invalid_agent_profile",
        message=str(error.detail),
    )


def _cron_interval_floor() -> int:
    """Shortest interval between fires the scheduler can actually honour."""
    return max(POLL_INTERVAL_SECONDS, get_config().service.scheduler_interval_seconds)


def _cron_errors(trigger: CronTrigger) -> list[DraftValidationError]:
    """Reject a schedule that asks to fire faster than the scheduler polls."""
    floor = _cron_interval_floor()
    if min_interval_seconds(trigger.schedule) >= floor:
        return []
    return [
        DraftValidationError(
            field="trigger.schedule",
            code="interval_too_short",
            message=(
                "This deployment fires an automation at most once every "
                f"{floor} seconds."
            ),
        )
    ]


def _event_type_errors(trigger: EventTrigger) -> list[DraftValidationError]:
    """Reject event keys this deployment cannot parse.

    Only sources publishing a known catalog can be checked. A custom webhook's
    event keys are whatever its own expression extracts, so anything matches.
    """
    label = SOURCE_LABELS.get(trigger.source, trigger.source)
    return [
        DraftValidationError(
            field="trigger.on",
            code="event_type_not_delivered",
            message=f"This deployment cannot parse '{pattern}' events from {label}.",
        )
        for pattern in trigger.event_patterns
        if pattern_can_match(trigger.source, pattern) is False
    ]


def _schema_errors(error: ValidationError) -> list[DraftValidationError]:
    """Translate Pydantic's report into field-addressed errors."""
    return [
        DraftValidationError(
            field=_error_field(item["loc"]),
            code=item["type"],
            message=item["msg"],
        )
        for item in error.errors()
    ]


def _error_field(loc: tuple[int | str, ...]) -> str | None:
    """Render a Pydantic error location as a dotted path into the draft.

    List positions become ``repos[0]``, and the tag Pydantic inserts for the
    discriminated trigger union is dropped so the path names only fields the
    caller actually sent. A whole-draft error has no path at all.
    """
    parts: list[str] = []
    for index, segment in enumerate(loc):
        if isinstance(segment, int):
            if parts:
                parts[-1] += f"[{segment}]"
            continue
        if index and loc[index - 1] == "trigger" and segment in _TRIGGER_TAGS:
            continue
        parts.append(segment)
    return ".".join(parts) or None
